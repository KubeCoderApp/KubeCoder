// Package renamecli is the testable decision/output/exit-mapping logic for the in-pod `kc env
// rename` command — the operator-invoked CLI that renames the pod's OWN env by calling surface ①
// with the per-env self-action token (D101), then waits for the new name to land in the per-pod
// /run/kubecoder/env-name file. It is a short-lived foreground CLI process, entirely off the worker
// server's serve path, and a THIN client: the controller owns the rename (trim/clear/validation —
// EP-01); the command passes the argument through (D-A3). It prints to Out/Err (never slog) and
// returns a process exit code; it NEVER calls os.Exit.
//
// Exit codes:
//   - 0 success (the rename applied; propagation observed OR "renamed, propagation unobserved"),
//   - 3 a refusal: 422 invalid name OR 409 name-conflict / env-deleting,
//   - 4 an authorization refusal: 403 (cross-env / non-whitelisted self-action),
//   - 5 controller unreachable: a transport failure OR a 503 that carried no problem document,
//   - 1 a fatal precondition (LoadErr) OR any other controller status (401/404/500).
//
// (The wrong-positional-count usage error — exit 2 — is raised by the cli.go cobra layer's
// ExactArgs(1) before NewDeps, so it never reaches here.)
package renamecli

import (
	"fmt"
	"io"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// Deps are the injectable seams Rename depends on. Production wires real seams (NewDeps); tests
// inject a faked client + buffer writers + a fakeClock + a scripted env-name read, and (for the
// precondition path) an explicit LoadErr with a nil Client.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId, the mounted env config). It is the {env-id} in
	// the rename route; the controller refuses any other env.
	EnvId string
	// Client is the outbound surface-① client. It is nil when LoadErr != "" (the client is never
	// constructed or dialed on a precondition failure).
	Client controllerclient.RenameClient
	// Out is the success-summary sink (exit 0 only). Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps): a config.Load
	// error OR an empty token/URL/env-id. Empty string means "preconditions OK". Rename maps a
	// non-empty LoadErr to exit 1 — the compilable, unit-testable home for the exit-1 guard.
	LoadErr string

	// --- the propagation-wait seams ---

	// NewClock builds a fresh clock per poll (overridable so the poll never sleeps in tests).
	NewClock func() clock
	// ReadEnvName reads the env-name file at the given path, returning (name, present, err) with the
	// trailing newline trimmed (the production seam is envname.Read; tests script a sequence).
	ReadEnvName func(path string) (string, bool, error)
	// EnvNamePath is the per-pod env-name file the poll watches (cfg.EnvNamePath, defaulted from
	// envname.DefaultPath).
	EnvNamePath string
}

// Rename resolves the request, calls surface ①, maps the controller response to the approved exit
// codes, prints, and (on success) runs the propagation-wait poll. It returns the process exit code
// and NEVER calls os.Exit. name is the verbatim CLI argument (no trim/clear here — EP-01 owns it).
func Rename(d Deps, name string) int {
	// Exit 1: a fatal precondition (a config.Load error OR an empty token/URL/env-id) recorded by
	// NewDeps. The client is never dialed (it is nil).
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.Rename(d.EnvId, name)
	switch res.Status {
	case controllerclient.RenameStatusOK:
		printSuccess(d.Out, res.Name)
		// The poll watches the controller's RETURNED name (the authoritative target — EP-01 may have
		// trimmed/cleared the arg), NOT the raw argument. A timeout is NON-failing (still exit 0).
		if !waitForName(d, res.Name) {
			fmt.Fprintln(d.Out, "renamed, propagation unobserved")
		}
		return 0
	case controllerclient.RenameStatusRefused:
		cliproblem.Report(d.Err, "rename refused", res.Problem, res.HTTPStatus, res.Err)
		return 3
	case controllerclient.RenameStatusForbidden:
		fmt.Fprintln(d.Err, "rename forbidden: this env's self-action token is not authorized for the request")
		return 4
	case controllerclient.RenameStatusUnavailable:
		fmt.Fprintln(d.Err, "controller unreachable:", cliproblem.Unavailable)
		return 5
	case controllerclient.RenameStatusTransport:
		fmt.Fprintln(d.Err, "controller unreachable:", res.Err)
		return 5
	default: // RenameStatusOther
		cliproblem.Report(d.Err, "rename failed", res.Problem, res.HTTPStatus, res.Err)
		return 1
	}
}

// printSuccess writes the concise success line: the new label, or a clear when the controller
// returned a null name.
func printSuccess(out io.Writer, name *string) {
	if name == nil {
		fmt.Fprintln(out, "renamed: display name cleared")
		return
	}
	fmt.Fprintf(out, "renamed: %s\n", *name)
}
