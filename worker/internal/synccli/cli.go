// Package synccli is the testable decision/output/exit-mapping logic for the in-pod `kc env
// sync` command — the operator-invoked CLI that reconciles the pod's OWN env by calling surface ①
// with the per-env self-action token (D101). It is a short-lived foreground CLI process, entirely
// off the worker server's serve path, and a THIN client: the controller owns the sync action
// (D043). It prints to Out/Err (never slog — the modes are a CLI, mirroring sessioncli) and returns
// a process exit code; it NEVER calls os.Exit.
package synccli

import (
	"fmt"
	"io"

	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// Modes are the three accepted --mode values. safe-sync is the default.
const (
	ModeSafe    = "safe-sync"
	ModePartial = "partial-sync"
	ModeFull    = "full-sync"
)

// Deps are the injectable seams Sync depends on. Production wires real seams (NewDeps); tests inject
// a faked client + buffer writers and (for the precondition paths) an explicit LoadErr with a nil
// Client.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId, the mounted env config — deliberately NOT the
	// pod env var). It is the {env-id} in the sync route; the controller refuses any other env.
	EnvId string
	// Client is the outbound surface-① client. It is nil when LoadErr != "" (the client is never
	// constructed or dialed on a precondition failure).
	Client controllerclient.Client
	// Out is the success-summary sink (exit 0 only). Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps):
	//   - config.Load returned an error (bad env.json / bad KUBECODER_CONTROL_PORT), OR
	//   - KUBECODER_ENV_TOKEN / KUBECODER_CONTROLLER_URL / the env-id is empty.
	// Empty string means "preconditions OK". Sync maps a non-empty LoadErr to exit 1 — this is the
	// compilable, unit-testable home for the exit-1 guard (synccli never reaches package main's
	// exit seam).
	LoadErr string
}

// Sync resolves the request, calls surface ①, maps the controller response to the approved exit
// codes, and prints. It returns the process exit code and NEVER calls os.Exit. mode is already
// validated by the cli.go layer (a bad value is an exit-2 usage error raised there before NewDeps).
func Sync(d Deps, mode string) int {
	// Exit 1: a fatal precondition (a config.Load error OR an empty token/URL/env-id) recorded by
	// NewDeps. The client is never dialed (it is nil).
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.Sync(d.EnvId, mode)
	switch res.Status {
	case controllerclient.StatusOK:
		printSummary(d.Out, res.Result)
		return 0
	case controllerclient.StatusConflict:
		if res.RestartReason != "" {
			// The safe-sync restart-required refusal, told from the env-not-running 409 by the
			// reason's presence alone (both are 409s). The reason is a clause, spliced into this
			// sentence; the re-run hint rides with it.
			fmt.Fprintf(d.Err, "sync refused: a restart is required because %s\n", res.RestartReason)
			fmt.Fprintf(d.Err, "re-run with --mode %s (reconcile without restart) or --mode %s (reconcile and restart)\n", ModePartial, ModeFull)
		} else {
			fmt.Fprintln(d.Err, "sync refused: the environment is not running")
		}
		return 3
	case controllerclient.StatusForbidden:
		fmt.Fprintln(d.Err, "sync forbidden: this env's self-action token is not authorized for the request")
		return 4
	case controllerclient.StatusTransport:
		fmt.Fprintln(d.Err, "controller unreachable:", res.Err)
		return 5
	default: // StatusOther
		fmt.Fprintf(d.Err, "sync failed: unexpected controller status %d\n", res.HTTPStatus)
		return 1
	}
}

// printSummary writes the concise human-readable success summary: the mode, any cloned repos, the
// controller's restart reason, and restartPerformed.
func printSummary(out io.Writer, r controllerclient.SyncResult) {
	fmt.Fprintf(out, "sync (%s): ok\n", r.Mode)

	if len(r.Repos) == 0 {
		fmt.Fprintln(out, "  repos: none cloned")
	} else {
		fmt.Fprintln(out, "  repos cloned:")
		for _, repo := range r.Repos {
			fmt.Fprintf(out, "    %s (%s)\n", repo.Path, repo.Outcome)
		}
	}

	if r.RestartReason == "" {
		fmt.Fprintln(out, "  restart needed: none")
	} else {
		fmt.Fprintf(out, "  restart needed: %s\n", r.RestartReason)
	}
	fmt.Fprintf(out, "  restart performed: %t\n", r.RestartPerformed)
}
