// Package cexec is the testable decision logic for the worker binary's `cexec <container> <cmd…>`
// subcommand: it execs into a sibling container in the SAME env pod, ssh-style, via client-go's
// tools/remotecommand against the pod `exec` subresource (D079). It is the worker's first
// Kubernetes client and its first local-terminal raw-mode handling.
//
// cexec is a short-lived foreground CLI command of the worker binary (like sessioncli's
// `session` subcommands), never part of the worker server's lifecycle. It discovers everything
// it needs at runtime — the own pod from the downward-API `POD_NAME` env var, the namespace from
// the SA mount, the API server + token + CA from rest.InClusterConfig() — and dials the API
// SERVER only, never the controller (BND-01/D002).
//
// Every external effect is an injectable seam on Deps; production wires the real client-go path
// (the WebSocket-preferred/SPDY-fallback executor, TerminalSizeQueue/SIGWINCH, and local raw-mode)
// in NewDeps (seams.go — the ONLY file importing k8s.io/* and golang.org/x/term). Everything that
// BUILDS the exec request and MAPS its result is a pure function tested with fakes — no real
// cluster, exec, network, PTY, or raw-mode in any unit test (A6). The curated env allowlist
// (forwardEnv) is the load-bearing security boundary (D031): the dev container's env holds
// projected catalog secrets + the control token, and only TERM/COLORTERM/LANG/LC_* ever cross
// into the author-supplied tool image.
package cexec

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"sort"
	"strings"
)

// Exit codes (A4):
//   - exitTransport (125): the exec stream broke (transport/stream failure). Distinguished from a
//     remote non-zero by a cexec-injected stderr line, not the code alone.
//   - exitSetup (255): cexec's own setup / usage error (missing POD_NAME, InClusterConfig failure,
//     namespace-read failure, bad args, the A3 mutual-exclusion violations).
//   - otherwise the remote command's exit code is passed through verbatim.
const (
	exitTransport = 125
	exitSetup     = 255
)

// TermState describes the local terminals for the PTY decision (injected, pure-testable).
type TermState struct {
	StdinTTY  bool
	StdoutTTY bool
}

// ExecPlan is the fully-resolved request the exec seam attaches. It is the pure output of Run's
// decision logic and the sole input the production transport consumes.
type ExecPlan struct {
	Namespace string
	Pod       string   // POD_NAME
	Container string   // the target sibling container
	Command   []string // always ["bash","-lc", <assembled body>]; there is no ["bash","-l"] variant
	Stdin     bool     // attach stdin (PTY, or a piped command); FALSE for -s (stdin already consumed)
	TTY       bool     // the PTY decision result (also gates local raw mode — V15)
	// EnvVars is the curated allowlist "K=V" pairs, exactly TERM/COLORTERM/LANG/LC_*. It is the
	// audit surface for the security boundary; the values are EXPORTED into Command's bash -lc body
	// (the pods/exec subresource cannot set remote env vars), so the seam does not re-apply them.
	EnvVars []string
}

// CodeExitError is the typed remote-exit-status error the exec seam returns when the remote
// command exits non-zero: its ExitStatus() is propagated verbatim (A4). client-go's
// remotecommand surfaces exactly this shape (k8s.io/client-go/util/exec.CodeExitError implements
// it); the production seam returns it directly and tests inject a fake implementing it.
type CodeExitError interface {
	error
	ExitStatus() int
}

// Deps are the injectable seams cexec depends on. Production wires real seams (NewDeps, seams.go);
// tests inject fakes and assert recorded effects + the returned exit code.
type Deps struct {
	// Stdin / Out / Err are the local streams. Out/Err are the diagnostic sinks (cexec is a CLI,
	// not the worker server — it prints to stderr, never slog); Stdin is the -s script source and
	// the piped/command stdin.
	Stdin io.Reader
	Out   io.Writer
	Err   io.Writer

	// Term reports whether the local stdin/stdout are TTYs (extends sessioncli's stdin-only isTTY
	// to also stat stdout — WK-03).
	Term func() TermState

	// Env is the source environment the allowlist filters (an injected map, never a direct
	// os.Environ() read in the transport — A6).
	Env map[string]string

	// Pwd / Home are the local working directory and the home dir for the cwd-mirror decision.
	Pwd  string
	Home string

	// PodName returns the own pod name (downward-API POD_NAME); empty => setup error (255).
	PodName func() (string, error)
	// Namespace reads the SA-mount namespace file explicitly (InClusterConfig carries none);
	// empty/unreadable => setup error (255).
	Namespace func() (string, error)
	// ConfigOK verifies rest.InClusterConfig() succeeds (the API-server config is reachable);
	// an error => setup error (255). The real *rest.Config it builds is held inside the seam.
	ConfigOK func() error

	// Exec attaches the resolved ExecPlan: it builds the WebSocket→SPDY executor, enters local raw
	// mode when plan.TTY, wires the initial size + SIGWINCH→TerminalSizeQueue, and streams. It
	// returns nil (success), a CodeExitError (remote non-zero), or any other error (transport).
	// The ctx is cancelled by Run on EVERY exit path (A7).
	Exec func(ctx context.Context, plan ExecPlan, stdin io.Reader, stdout, stderr io.Writer) error
}

// Run is the cexec entrypoint: it parses the grammar, resolves discovery, builds the exec plan,
// attaches via the seam, and maps the result to a process exit code. It NEVER calls os.Exit — the
// code is returned up to main so the seam's deferred terminal-restore (V15) always runs first.
func Run(d Deps, argv []string) int {
	inv, err := parse(argv)
	if err != nil {
		// Q2: a LEADING -h/--help prints cexec's own usage to stdout and exits 0 — a help request,
		// not a setup error. Every other parse error is a usage error mapped to 255.
		if errors.Is(err, errHelp) {
			fmt.Fprintln(d.Out, Usage())
			return 0
		}
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	// Discovery — every failure here is a setup error (255, A4).
	pod, err := d.PodName()
	if err != nil || pod == "" {
		fmt.Fprintln(d.Err, "cexec: POD_NAME not set:", errOrMissing(err))
		return exitSetup
	}
	if err := d.ConfigOK(); err != nil {
		fmt.Fprintln(d.Err, "cexec: not running in-cluster:", err)
		return exitSetup
	}
	ns, err := d.Namespace()
	if err != nil || ns == "" {
		fmt.Fprintln(d.Err, "cexec: cannot read service-account namespace:", errOrMissing(err))
		return exitSetup
	}

	plan, err := buildPlan(d, inv, ns, pod)
	if err != nil {
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	// One cancelable context drives the stream; cancel on EVERY exit path so the SIGWINCH watcher
	// and the stream tear down and nothing leaks (A7).
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	stdin := selectStdin(d, plan)
	execErr := d.Exec(ctx, plan, stdin, d.Out, d.Err)
	return mapExit(d, execErr)
}

// watchTerminatingSignal is the pure signal→cleanup POLICY for an interactive raw-mode session
// (the testable half of the V15/A7 signal guard — A6 keeps the real os/signal + term.Restore +
// os.Exit wiring in seams.go). It blocks until EITHER the session ends normally (done closes —
// the normal/error return path the deferred restore already covers) OR a terminating signal
// arrives. On a signal it runs cleanup (restore the local terminal + cancel the exec stream) and
// then exit(sig); on done first it returns having done NEITHER. It services at most one event, so
// cleanup/exit fire at most once.
func watchTerminatingSignal(sigCh <-chan os.Signal, done <-chan struct{}, cleanup func(), exit func(os.Signal)) {
	select {
	case <-done:
		return
	case sig := <-sigCh:
		cleanup()
		exit(sig)
	}
}

// buildPlan assembles the ExecPlan from a parsed Invocation + resolved discovery: it decides the
// PTY, mirrors the cwd (warning to stderr on a dev-only path), reads the -s script when present,
// assembles the `bash -lc` body, and filters the env allowlist. Pure but for the -s stdin read.
func buildPlan(d Deps, inv Invocation, ns, pod string) (ExecPlan, error) {
	pty := decidePTY(inv.PTYForce, d.Term(), inv.ScriptStdin)

	cdTarget, warn := decideCwd(d.Pwd, d.Home, inv.Container)
	if warn != "" {
		fmt.Fprintln(d.Err, "cexec:", warn)
	}

	// The Kubernetes pods/exec subresource has NO way to set env vars on the remote process
	// (PodExecOptions carries none), so the curated allowlist is exported INTO the bash -lc body.
	// forwardEnv is the load-bearing filter; exportPrefix renders it as shell exports.
	envVars := forwardEnv(d.Env)
	body, attachStdin, err := assembleBody(d, inv, cdTarget, exportPrefix(envVars))
	if err != nil {
		return ExecPlan{}, err
	}

	return ExecPlan{
		Namespace: ns,
		Pod:       pod,
		Container: inv.Container,
		Command:   []string{"bash", "-lc", body},
		Stdin:     attachStdin,
		TTY:       pty,
		EnvVars:   envVars,
	}, nil
}

// assembleBody builds the `bash -lc` body and reports whether stdin must be attached for the
// stream. envPrefix is the curated `export …; ` clause (empty when nothing is forwarded). The
// command form joins RemoteArgv verbatim after a `cd <target> &&` prefix; the -s form reads the
// whole script from stdin and prepends `cd <target>\n` (cwd-mirroring still applies — A3), with
// stdin NOT attached to the stream (it was already consumed into the body).
//
// cdTarget is single-quote-escaped (shellSingleQuote) at both assembly sites: it is derived from
// the local $PWD (os.Getwd), which can contain shell metacharacters (`;`, `$()`, backticks,
// newlines, spaces) from a hostile directory name. Quoting it neutralizes shell injection across
// the author-supplied-image boundary the feature polices (R5/D031).
func assembleBody(d Deps, inv Invocation, cdTarget, envPrefix string) (body string, attachStdin bool, err error) {
	cd := "cd " + shellSingleQuote(cdTarget)
	if inv.ScriptStdin {
		script, err := io.ReadAll(d.Stdin)
		if err != nil {
			return "", false, fmt.Errorf("cannot read script from stdin: %w", err)
		}
		return envPrefix + cd + "\n" + string(script), false, nil
	}
	joined := strings.Join(inv.RemoteArgv, " ")
	return envPrefix + cd + " && " + joined, true, nil
}

// exportPrefix renders the curated "K=V" allowlist as a leading `export K='V' …; ` shell clause
// (empty when nothing is forwarded). Each value is single-quote-escaped so a value with spaces or
// shell metacharacters (e.g. a locale string) is passed literally. The exports run inside the
// remote login shell before the cwd `cd` + the command/script.
func exportPrefix(envVars []string) string {
	if len(envVars) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString("export")
	for _, kv := range envVars {
		i := strings.IndexByte(kv, '=')
		key, val := kv[:i], kv[i+1:]
		b.WriteString(" ")
		b.WriteString(key)
		b.WriteString("=")
		b.WriteString(shellSingleQuote(val))
	}
	b.WriteString("; ")
	return b.String()
}

// shellSingleQuote wraps s in single quotes, escaping embedded single quotes the POSIX way
// ('\”) so the value is passed to the remote shell literally.
func shellSingleQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

// selectStdin returns the stdin reader for the stream: the command form attaches the local stdin
// (a piped command or a PTY); the -s form already consumed stdin into the body, so it attaches
// nothing.
func selectStdin(d Deps, plan ExecPlan) io.Reader {
	if !plan.Stdin {
		return nil
	}
	return d.Stdin
}

// decidePTY decides whether to allocate a remote PTY (and, equivalently, whether to enter local
// raw mode — V15). -s forces it off (it consumes stdin as the script; `-t -s` was already
// rejected at parse). Else -t/-T force; the default is a PTY iff BOTH stdin and stdout are TTYs
// (the ssh default — WK-03).
func decidePTY(force *bool, term TermState, scriptStdin bool) bool {
	if scriptStdin {
		return false
	}
	if force != nil {
		return *force
	}
	return term.StdinTTY && term.StdoutTTY
}

// decideCwd mirrors the local cwd into the remote command (valid because /work + home are
// identical paths both sides). If pwd is under /work or under home it is mirrored verbatim with no
// warning; otherwise it is a dev-container-only path, so it falls back to home and returns a
// stderr warning — the command degrades, it never fails (R4/WK-04). The target FS is not probed
// (best-effort prefix check; mirror correctness rests on the identical-path premise).
func decideCwd(pwd, home, container string) (target, warn string) {
	if underPath(pwd, "/work") || underPath(pwd, home) {
		return pwd, ""
	}
	return home, fmt.Sprintf("cwd %s not present in container %s; running from %s", pwd, container, home)
}

// underPath reports whether p is base itself or a descendant of base (a best-effort prefix check;
// it does not resolve symlinks or probe the FS).
func underPath(p, base string) bool {
	if base == "" {
		return false
	}
	if p == base {
		return true
	}
	return strings.HasPrefix(p, strings.TrimRight(base, "/")+"/")
}

// forwardEnv is the curated env allowlist (the load-bearing security boundary, D031/R5). It keeps
// EXACTLY the keys TERM, COLORTERM, LANG, and any LC_* (prefix) that are ALSO valid POSIX env
// names, as "K=V" pairs, and drops EVERYTHING else — secrets (KUBECODER_CONTROL_TOKEN, GH_TOKEN,
// projected catalog vars) never cross into the author-supplied tool image, and a malformed key
// name (which would inject shell when written into the export clause) is never forwarded. It is a
// pure function over an INJECTED map (never a direct os.Environ() read — A6) so its exclusion
// guarantee is falsifiably testable. The output is sorted for determinism.
func forwardEnv(src map[string]string) []string {
	out := make([]string, 0, len(src))
	for k, v := range src {
		if envAllowed(k) {
			out = append(out, k+"="+v)
		}
	}
	sort.Strings(out)
	return out
}

// posixEnvName matches a strict POSIX shell environment-variable name: a leading letter or
// underscore followed by letters, digits, or underscores. A key that does not match is never a
// legitimate var to forward — and, written raw into an `export KEY=…` statement, would inject
// shell (e.g. `LC_x; echo PWNED`). envAllowed rejects any non-conforming key so the curated set
// is both the four-pattern allowlist AND made up exclusively of POSIX-valid names.
var posixEnvName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// envAllowed reports whether an env key is on the curated allowlist: exactly TERM, COLORTERM,
// LANG, or any LC_* key. A key whose NAME is not a valid POSIX env-var name is rejected regardless
// of prefix — a malformed name can never be a legitimate forward, and emitting it raw into an
// `export` statement would inject shell (R5/D031).
func envAllowed(key string) bool {
	if !posixEnvName.MatchString(key) {
		return false
	}
	switch key {
	case "TERM", "COLORTERM", "LANG":
		return true
	}
	return strings.HasPrefix(key, "LC_")
}

// mapExit maps the exec seam's result to a process exit code (A4): nil → 0; a typed CodeExitError
// → its remote code VERBATIM (so `cexec c false` → 1); any other (transport/stream) error → a
// clear stderr distinguisher line + 125.
func mapExit(d Deps, err error) int {
	if err == nil {
		return 0
	}
	if ce, ok := err.(CodeExitError); ok {
		return ce.ExitStatus()
	}
	fmt.Fprintln(d.Err, "cexec: connection/stream failed:", err)
	return exitTransport
}

// errOrMissing renders a discovery error, or a "not set / empty" sentinel when the seam returned
// no error but an empty value.
func errOrMissing(err error) interface{} {
	if err != nil {
		return err
	}
	return "value is empty"
}
