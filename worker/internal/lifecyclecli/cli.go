// Package lifecyclecli is the testable decision/output/exit-mapping logic for the two in-pod
// lifecycle self-actions — `kc env restart` and `kc env stop` — which act on the pod's OWN env by
// calling surface ① with the per-env self-action token (D101). Both are short-lived foreground CLI
// processes, entirely off the worker server's serve path, and THIN clients: the controller owns the
// action (D043). They print to Out/Err (never slog — the `kc` modes are a CLI) and return a process
// exit code; they NEVER call os.Exit.
//
// Both verbs kill the caller's own pod mid-command. The controller answers before teardown reaps the
// caller, so the contract is the answer, not the process surviving.
//
// Exit codes, the shape every controller-dialling `kc` command shares: 0 accepted, 3 a refusal
// (409 / 422 / a 503 that carried a problem document), 4 a 403, 5 unreachable — a transport failure
// or a document-less 503, which nothing considered — 1 a fatal precondition or any other status.
package lifecyclecli

import (
	"fmt"
	"io"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// Deps are the injectable seams Restart and Stop depend on. Production wires real seams (NewDeps);
// tests inject a faked client + buffer writers and (for the precondition paths) an explicit LoadErr
// with a nil Client.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId, the mounted env config — deliberately NOT the
	// pod env var). It is the {env-id} in both routes; the controller refuses any other env.
	EnvId string
	// Client is the outbound surface-① client. It is nil when LoadErr != "" (the client is never
	// constructed or dialed on a precondition failure).
	Client controllerclient.LifecycleClient
	// Out is the acceptance sink (exit 0 only). Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps):
	//   - config.Load returned an error (bad env.json / bad KUBECODER_CONTROL_PORT), OR
	//   - KUBECODER_ENV_TOKEN / KUBECODER_CONTROLLER_URL / the env-id is empty.
	// Empty string means "preconditions OK". A non-empty LoadErr maps to exit 1 — this is the
	// compilable, unit-testable home for the exit-1 guard (the package never reaches package main's
	// exit seam).
	LoadErr string
}

// Restart applies the env's on-disk config by recreating its pod. The controller validates FIRST, so
// a refusal here means nothing was touched and the old pod is still serving this very command.
func Restart(d Deps) int {
	return act(d, "restart", "restart accepted: this environment is being recreated",
		controllerclient.LifecycleClient.Restart)
}

// Stop stops the env, and therefore this pod.
func Stop(d Deps) int {
	// An in-pod stop runs from a live pod, so the controller's already-stopped 200 is unreachable
	// from here and "stopping" is always the truth.
	return act(d, "stop", "stop accepted: this environment is stopping",
		controllerclient.LifecycleClient.Stop)
}

// act runs one verb: precondition guard, the call, then the response→exit mapping. call is a METHOD
// EXPRESSION rather than a method value because Deps.Client is nil on the precondition path, where
// binding a receiver would panic before the guard ever ran.
func act(d Deps, verb, accepted string, call func(controllerclient.LifecycleClient, string) controllerclient.LifecycleResponse) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := call(d.Client, d.EnvId)
	if res.Status == controllerclient.LifecycleOK {
		fmt.Fprintln(d.Out, accepted)
		return 0
	}
	return Failure(d.Err, verb, res)
}

// Failure writes a failed answer's message to w, led by verb, and returns its exit code. It is every
// outcome but LifecycleOK, and `kc env check` and the `kc timer` verbs share it.
func Failure(w io.Writer, verb string, res controllerclient.LifecycleResponse) int {
	switch res.Status {
	case controllerclient.LifecycleRefused:
		cliproblem.Report(w, verb+" refused", res.Problem, res.HTTPStatus, res.Err)
		return 3
	case controllerclient.LifecycleForbidden:
		fmt.Fprintf(w, "%s forbidden: this env's self-action token is not authorized for the request\n", verb)
		return 4
	case controllerclient.LifecycleUnavailable:
		fmt.Fprintln(w, "controller unreachable:", cliproblem.Unavailable)
		return 5
	case controllerclient.LifecycleTransport:
		fmt.Fprintln(w, "controller unreachable:", res.Err)
		return 5
	default: // LifecycleOther
		cliproblem.Report(w, verb+" failed", res.Problem, res.HTTPStatus, res.Err)
		return 1
	}
}
