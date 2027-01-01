// Package statuscli is the testable decision/output/exit-mapping logic for the in-pod `kc status`
// command — the system-health check: is the worker daemon reachable, and is the controller reachable
// AND authenticated? It is a short-lived foreground CLI process, off the worker server's serve path.
// It prints to Out/Err (never slog — the CLI convention, D155) and returns a process exit code; it
// NEVER calls os.Exit.
//
// The two checks are (a) ONE loopback probe of the daemon's unauthenticated GET /healthz on the
// surface-③ control port (127.0.0.1:{ControlPort}, no token) and (b) the authenticated env self-read
// GET /environments/{envId} (D184) with the per-env self-action token — success proves the
// controller reachable AND the token accepted, and yields this env's name, phase (with the setup state
// beside a running one), mode (D205) and issue channel (D165) to display, so an in-pod agent learns from the report alone that its
// environment is in recovery mode and what the controller refused. BOTH
// checks always run and always print: a failing first check never suppresses the second, and the
// two outcomes "controller unreachable" and "controller reachable but not authenticated" are
// distinct in both the text and the exit behaviour.
package statuscli

import (
	"fmt"
	"io"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// Deps are the injectable seams Run depends on. Production wires the real loopback probe + self-read
// client (NewDeps); tests inject a fake WorkerProbe + a faked EnvReadClient + buffer writers and (for
// the precondition path) an explicit LoadErr.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId, the mounted env config); the {env-id} in the
	// self-read route.
	EnvId string
	// WorkerProbe is the daemon-health seam: it returns nil on a healthy loopback /healthz 200 and an
	// error otherwise (unreachable, or a non-200), so the check is unit-testable without a real
	// listener.
	WorkerProbe func() error
	// Client is the authenticated env self-read. It is nil when LoadErr != "".
	Client controllerclient.EnvReadClient
	// Out is the health-report sink (the report always prints, pass or fail); Err is the
	// precondition-failure sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps): a config.Load
	// error, or an empty KUBECODER_CONTROLLER_URL / KUBECODER_ENV_TOKEN / env-id. Empty string means
	// "preconditions OK". Run maps a non-empty LoadErr to exit 1 (a broken/outdated pod), printing to
	// Err and running neither check.
	LoadErr string
}

// Run runs both health checks, prints the report, and returns the process exit code — NEVER
// os.Exit. Exit 0 only when BOTH checks pass; exit 1 when either fails, or on a precondition failure.
// The whole report goes to Out (it is the command's primary output; the exit code is the machine
// signal a script reads); only the precondition diagnostic goes to Err.
func Run(d Deps) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	// (a) worker daemon: one loopback /healthz probe.
	workerErr := d.WorkerProbe()
	if workerErr == nil {
		fmt.Fprintln(d.Out, "worker daemon:  ok (reachable)")
	} else {
		fmt.Fprintf(d.Out, "worker daemon:  FAILED (unreachable: %v)\n", workerErr)
	}

	// (b) controller: the authenticated env self-read. It always runs, even when (a) failed.
	res := d.Client.SelfRead(d.EnvId)
	controllerOK := res.Status == controllerclient.EnvReadOK
	switch res.Status {
	case controllerclient.EnvReadOK:
		fmt.Fprintln(d.Out, "controller:     ok (reachable, authenticated)")
		fmt.Fprintf(d.Out, "environment:    %s (%s)\n", displayName(res.Env, d.EnvId), res.Env.StatusText())
		fmt.Fprintf(d.Out, "mode:           %s\n", res.Env.Mode)
		printIssues(d.Out, res.Env.Issues)
	case controllerclient.EnvReadUnauthenticated:
		fmt.Fprintf(d.Out, "controller:     FAILED (reachable but not authenticated: HTTP %d)\n", res.HTTPStatus)
	case controllerclient.EnvReadUnavailable:
		fmt.Fprintf(d.Out, "controller:     FAILED (unreachable: %s)\n", cliproblem.Unavailable)
	case controllerclient.EnvReadTransport:
		fmt.Fprintf(d.Out, "controller:     FAILED (unreachable: %v)\n", res.Err)
	default: // EnvReadOther
		fmt.Fprintf(d.Out, "controller:     FAILED (%s)\n", cliproblem.Line(res.Problem.Title, res.HTTPStatus, res.Err))
		printDetail(d.Out, res.Problem.Detail)
	}

	if workerErr != nil || !controllerOK {
		return 1
	}
	return 0
}

// printIssues renders the env's error/warning channel (D165) under the health report: severity and
// title per entry, with the detail's lines indented below it. An env with no issues prints no block
// at all: the block is the report's variable tail, unlike the two check lines and the mode, which
// always print.
func printIssues(out io.Writer, issues []controllerclient.Issue) {
	if len(issues) == 0 {
		return
	}
	fmt.Fprintln(out)
	fmt.Fprintln(out, "issues:")
	for _, issue := range issues {
		fmt.Fprintf(out, "  [%s] %s\n", issue.Severity, issue.Title)
		printDetail(out, issue.Detail)
	}
}

// printDetail writes prose beneath the line it belongs to, one indented line per source line — the
// report's one shape for a detail, whether it came from the issue channel or from the problem
// document a refused self-read carried.
func printDetail(out io.Writer, detail string) {
	if detail == "" {
		return
	}
	for _, line := range strings.Split(detail, "\n") {
		fmt.Fprintf(out, "    %s\n", line)
	}
}

// displayName is the env's display name when set (D112), else the env-id — the same fall-back every
// consumer applies to a null name.
func displayName(env controllerclient.Environment, envId string) string {
	if env.Name != nil && *env.Name != "" {
		return *env.Name
	}
	return envId
}
