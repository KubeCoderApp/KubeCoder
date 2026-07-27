// Package cexec is the testable decision logic for the worker binary's `cexec <container> <cmd…>`
// subcommand: it execs into a sibling container in the SAME env pod via client-go's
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
// cluster, exec, network, PTY, or raw-mode in any unit test (A6). cexec mirrors its invocation
// environment into the tool image minus the KUBECODER_* platform block and a curated denylist
// (forwardEnv): shell/runtime bookkeeping, k8s service-links, and toolchain-poisoning vars are
// dropped, HOME is kept, and GH_TOKEN + catalog vars still cross (accepted, R1/D-7 — D031 isolation
// is retired for tool sidecars). The KUBECODER_* platform vars are dropped because the controller
// projects them onto every tool sidecar natively (slice 088), so a mirrored copy would only
// export-shadow the container's own authoritative value. The remote command runs under the tool's
// per-tool login shell (default `bash`; a near-scratch image such as the kaniko toolchain may declare
// `sh`), with the caller's argv single-quote-escaped into the `-lc` body so the remote shell re-parses
// it back to EXACTLY the argv cexec was given (argv-exact, like kubectl exec — D183; expansion happens
// in the caller's shell, and `sh -c '…'` is the explicit route to remote shell features). When the target container
// declares an activation wrapper it is prepended to the remote command, and a cheap on-connect probe
// warns on parity gaps and hard-errors on a broken declared wrapper (slice 055 / D117); a tool may
// carry a skip-parity flag that mutes the passwd/HOME parity warnings — the wrapper hard error is
// never muted (slice 073).
package cexec

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/manual"
)

// Exit codes (A4):
//   - exitTransport (125): the exec stream broke (transport/stream failure). Distinguished from a
//     remote non-zero by a cexec-injected stderr line, not the code alone.
//   - exitSetup (255): cexec's own setup / usage error (missing POD_NAME, InClusterConfig failure,
//     namespace-read failure, bad args, the A3 mutual-exclusion violations, a malformed activation
//     file, or a declared activation wrapper the preflight cannot resolve).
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
	Command   []string // always [<shell>,"-lc", <assembled body>] — <shell> is the tool's per-tool login shell (default "bash"); there is no [<shell>,"-l"] variant
	Stdin     bool     // attach stdin (PTY, or a piped command); FALSE for -s (stdin already consumed)
	TTY       bool     // the PTY decision result (also gates local raw mode — V15)
	// EnvVars is the mirrored "K=V" env pairs — the invocation environment minus the KUBECODER_*
	// platform block and the curated denylist (see forwardEnv), always including HOME and the
	// surviving secrets (GH_TOKEN, catalog vars — accepted, R1/D-7). The values are EXPORTED into
	// Command's `<shell> -lc` body (the pods/exec subresource cannot set remote env vars), so the seam
	// does not re-apply them.
	EnvVars []string
}

// ProbeRequest is the fully-resolved on-connect preflight probe the Probe seam runs: ONE non-TTY,
// no-stdin exec round-trip in the target container whose captured stdout the pure interpreter reads
// (slice 055 / WK-04). Command is always [<shell>,"-lc", <probe body>], under the same per-tool
// login shell as the real command.
type ProbeRequest struct {
	Namespace string
	Pod       string
	Container string
	Command   []string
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

	// Env is the source environment the denylist filters (an injected map, never a direct
	// os.Environ() read in the transport — A6).
	Env map[string]string

	// Activation delivers the per-tool activation map (the controller-projected
	// KUBECODER_TOOL_ACTIVATION_JSON file, D117/IC-02). Each per-tool value is the object
	// {shell, skipParityChecks, activationWrapper} the controller writes for every tool. ok=false =>
	// the file is absent or unreadable => resolve to all-defaults (bash shell, no skip, no wrapper),
	// proceed (A4). ok=true => return the raw JSON bytes to parse; a parse failure (including an
	// empty/0-byte file, or an old array-form value) is a setup error (255). It is a seam so the pure
	// resolveActivation/parseActivation logic is fakeable with no filesystem.
	Activation func() (data []byte, ok bool)

	// Probe runs the on-connect preflight body as ONE non-TTY, no-stdin exec round-trip in the
	// target container and returns captured stdout. A non-nil err is a probe-transport failure,
	// treated as advisory (warn + proceed to the real exec). Distinct from Exec so tests assert the
	// probe request separately from the real exec and the real exec stays byte-for-byte as today.
	Probe func(ctx context.Context, req ProbeRequest) (stdout string, err error)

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
		//
		// This is the ONE help surface cobra never renders (DisableFlagParsing keeps `-h` away from it,
		// WK-08), so the manual footer every other `kc <cmd> -h` gets from the root's usage template has
		// to be appended here — for `kc cexec -h` and for the bare `cexec` symlink alike. It is appended,
		// not baked into usageText, because cobra renders that text as the command's Long: a footer
		// inside it would print twice under `kc help cexec` (slice 084).
		if errors.Is(err, errHelp) {
			fmt.Fprintln(d.Out, Usage())
			fmt.Fprint(d.Out, manual.Footer)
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

	// Resolve the target's activation — the per-tool login shell, the skip-parity flag, and the
	// activation wrapper (D117/IC-02). A malformed activation file is a setup error (255) — an
	// unambiguous controller bug — surfaced before any exec (A4). Absent/unreadable file or no key →
	// all-defaults (bash shell, no skip, no wrapper); an empty/zero-value shell normalizes to bash.
	act, err := resolveActivation(d, inv.Container)
	if err != nil {
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	plan, err := buildPlan(d, inv, ns, pod, act)
	if err != nil {
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	// One cancelable context drives the stream; cancel on EVERY exit path so the SIGWINCH watcher
	// and the stream tear down and nothing leaks (A7). The defer is registered BEFORE preflight so
	// the preflight-stop return path also tears the probe ctx down.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// On-connect preflight (WK-04): warn on parity gaps, hard-error (no real exec) on a broken
	// declared wrapper. It runs before the real exec and shares the run's cancelable ctx. A
	// skip-parity tool mutes only the passwd/HOME warnings; the wrapper hard error still fires.
	if code, stop := preflight(ctx, d, plan, act); stop {
		return code
	}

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
// assembles the `<shell> -lc` body (prepending the resolved activation wrapper, if any) under the
// tool's per-tool login shell, and filters the env denylist. Pure but for the -s stdin read.
func buildPlan(d Deps, inv Invocation, ns, pod string, act toolActivation) (ExecPlan, error) {
	pty := decidePTY(inv.PTYForce, d.Term(), inv.ScriptStdin)

	cdTarget, warn := decideCwd(d.Pwd, d.Home, inv.Container)
	if warn != "" {
		fmt.Fprintln(d.Err, "cexec:", warn)
	}

	// The Kubernetes pods/exec subresource has NO way to set env vars on the remote process
	// (PodExecOptions carries none), so the mirrored env is exported INTO the `<shell> -lc` body.
	// forwardEnv is the load-bearing filter; exportPrefix renders it as shell exports.
	envVars := forwardEnv(d.Env)
	body, attachStdin, err := assembleBody(d, inv, cdTarget, exportPrefix(envVars), act)
	if err != nil {
		return ExecPlan{}, err
	}

	return ExecPlan{
		Namespace: ns,
		Pod:       pod,
		Container: inv.Container,
		Command:   []string{act.Shell, "-lc", body},
		Stdin:     attachStdin,
		TTY:       pty,
		EnvVars:   envVars,
	}, nil
}

// heredocSentinel terminates the -s script's quoted heredoc when an activation wrapper wraps it.
// The heredoc is single-quoted (`<<'…'`) so the script is passed VERBATIM with no expansion; the
// only failure mode is a script line EXACTLY equal to this token terminating the heredoc early, so
// the token is chosen unlikely enough to make that effectively impossible.
const heredocSentinel = "__CEXEC_ACTIVATION_HEREDOC__"

// assembleBody builds the `<shell> -lc` body and reports whether stdin must be attached for the
// stream. envPrefix is the mirrored `export …; ` clause (empty when nothing is forwarded); act
// carries the resolved per-tool login shell and the activation-wrapper argv (nil when none is
// declared). Body order is load-bearing: exports, then the `cd`, then the (quoted) wrapper, then the
// command — so the tool image's own login-shell PATH and the wrapper's activation both take effect
// before the command runs.
//
//   - Command form: `<exports>cd '<t>' && <wrapper…> <quoted argv…>` — each RemoteArgv element is
//     single-quote-escaped then joined (quoteArgv), so the remote shell re-parses the clause back
//     to exactly the caller's argv (D183).
//   - -s script form, no wrapper: `<exports>cd '<t>'\n<script>` — byte-identical to today.
//   - -s script form, wrapper: `<exports>cd '<t>' && <wrapper…> <shell> -s <<'SENTINEL'\n<script>\nSENTINEL`
//     — the wrapper wraps an inner `<shell> -s` (non-login) fed the script through a quoted heredoc,
//     so stdin stays unattached and the script is passed verbatim; the trailing `\n<sentinel>` always
//     puts the terminator on its own line regardless of whether the script ends in a newline. The
//     inner shell token is act.Shell written LITERALLY/UNQUOTED, so a `bash` tool reproduces today's
//     `bash -s` byte-for-byte (the login property is delivered by the outer `<shell> -lc`).
//
// cdTarget is single-quote-escaped (shellSingleQuote) at every assembly site: it is derived from
// the local $PWD (os.Getwd), which can contain shell metacharacters (`;`, `$()`, backticks,
// newlines, spaces) from a hostile directory name. Quoting it neutralizes shell injection across
// the author-supplied-image boundary the feature polices (R5/D031); each wrapper argv element is
// quoted the same way (A5/V28).
func assembleBody(d Deps, inv Invocation, cdTarget, envPrefix string, act toolActivation) (body string, attachStdin bool, err error) {
	cd := "cd " + shellSingleQuote(cdTarget)
	wp := wrapperPrefix(act.Wrapper)
	if inv.ScriptStdin {
		script, err := io.ReadAll(d.Stdin)
		if err != nil {
			return "", false, fmt.Errorf("cannot read script from stdin: %w", err)
		}
		if wp == "" {
			return envPrefix + cd + "\n" + string(script), false, nil
		}
		return envPrefix + cd + " && " + wp + act.Shell + " -s <<'" + heredocSentinel + "'\n" + string(script) + "\n" + heredocSentinel, false, nil
	}
	return envPrefix + cd + " && " + wp + quoteArgv(inv.RemoteArgv), true, nil
}

// quoteArgv renders the remote command argv as a single shell clause, single-quote-escaping each
// element then joining (the same A5/V28 rule as wrapperPrefix): the remote login shell re-parses
// the clause back to EXACTLY the argv the caller passed — argv boundaries, embedded quotes,
// newlines, and empty-string elements all survive the round-trip. This is what makes
// `cexec tool sh -c 'exit 7'` run `sh -c 'exit 7'` remotely instead of collapsing (D183).
func quoteArgv(argv []string) string {
	quoted := make([]string, len(argv))
	for i, elem := range argv {
		quoted[i] = shellSingleQuote(elem)
	}
	return strings.Join(quoted, " ")
}

// wrapperPrefix renders an activation-wrapper argv as a leading `'<argv0>' '<arg1>' … ` clause
// (empty when no wrapper is declared): each element is single-quote-escaped (A5/V28 — quote each
// element THEN join THEN prepend) so a legitimate element containing a space or metacharacter keeps
// its argv boundary and cannot inject shell. The trailing space separates it from the command.
func wrapperPrefix(wrapper []string) string {
	if len(wrapper) == 0 {
		return ""
	}
	quoted := make([]string, len(wrapper))
	for i, elem := range wrapper {
		quoted[i] = shellSingleQuote(elem)
	}
	return strings.Join(quoted, " ") + " "
}

// defaultShell is the per-tool login shell every tool defaults to (IC-02). An absent activation
// file, an absent container key, or an empty/zero-value shell all normalize to it, so every existing
// tool stays byte-for-byte unchanged.
const defaultShell = "bash"

// activationEntry is the RAW per-tool object parsed from the widened tool-activation channel value
// (IC-02) — the controller writes exactly these key spellings (`shell` / `skipParityChecks` /
// `activationWrapper`) for EVERY tool. It is NOT a wire type (no codegen). Its zero value (an absent
// container key) normalizes to all-defaults through normalizeActivation.
type activationEntry struct {
	Shell             string   `json:"shell"`
	SkipParityChecks  bool     `json:"skipParityChecks"`
	ActivationWrapper []string `json:"activationWrapper,omitempty"`
}

// toolActivation is the RESOLVED, defaulted per-tool activation the rest of cexec consumes: the
// login shell (never empty — normalized to defaultShell), the skip-parity flag, and the wrapper argv
// (nil when none is declared).
type toolActivation struct {
	Shell            string
	SkipParityChecks bool
	Wrapper          []string
}

// resolveActivation reads the activation seam and resolves the target container's activation into a
// normalized toolActivation (D117/IC-02). An absent/unreadable file (ok=false) → all-defaults (bash
// shell, no skip, no wrapper); proceed (A4). A malformed activation file → a non-nil error the caller
// maps to a setup exit (255). A present map without the container's key resolves through the zero
// activationEntry to the same all-defaults (absent-key === all-defaults, via the single normalization
// path); an empty/zero-value shell normalizes to bash.
func resolveActivation(d Deps, container string) (toolActivation, error) {
	data, ok := d.Activation()
	if !ok {
		return normalizeActivation(activationEntry{}), nil
	}
	m, err := parseActivation(data)
	if err != nil {
		return toolActivation{}, err
	}
	return normalizeActivation(m[container]), nil
}

// normalizeActivation applies the single, uniform defaulting to a raw activationEntry: an empty
// shell becomes defaultShell; the skip-parity flag and the wrapper argv carry through as-is (a nil
// wrapper stays nil).
func normalizeActivation(e activationEntry) toolActivation {
	shell := e.Shell
	if shell == "" {
		shell = defaultShell
	}
	return toolActivation{
		Shell:            shell,
		SkipParityChecks: e.SkipParityChecks,
		Wrapper:          e.ActivationWrapper,
	}
}

// parseActivation parses the controller-projected activation JSON into the in-process
// {"<container>": <activationEntry>} map (IC-02; NOT a wire type — no codegen). The per-tool value is
// the object {shell, skipParityChecks, activationWrapper} the controller writes for every tool. It is
// a pure helper so the parse/error behaviour is fakeable. An empty or 0-byte input is malformed JSON
// and returns an error (fail loud): the controller always writes at least `{}`, so a present-but-empty
// file is only ever a controller/mount bug (A4 / plan-review Minor-5). This is a full clean break —
// an old array-form per-tool value now fails to parse (a type error → 255), no dual-format tolerance.
func parseActivation(data []byte) (map[string]activationEntry, error) {
	var m map[string]activationEntry
	if err := json.Unmarshal(data, &m); err != nil {
		return nil, fmt.Errorf("malformed tool-activation JSON: %w", err)
	}
	return m, nil
}

// exportPrefix renders the mirrored "K=V" env set as a leading `export K='V' …; ` shell clause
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

// forwardEnv mirrors the invocation environment into the tool image, in full: ambient − KUBECODER_*
// − the curated denylist. It keeps every key that is a valid POSIX env name, is NOT KUBECODER_*-
// prefixed, and is not denied, as "K=V" pairs. HOME always crosses (a minimal-image HOME fix);
// GH_TOKEN, catalog vars, and arbitrary user vars still cross — accepted (R1/D-7). The KUBECODER_*
// platform vars are dropped because the controller projects them onto every tool sidecar natively
// (slice 088), so a mirrored copy would only export-shadow the container's own authoritative value.
// A malformed key name (which would inject shell when written into the export clause) is dropped by
// the POSIX-name guard BEFORE both the prefix exclusion and the denylist. It is a pure function over
// an INJECTED map (never a direct os.Environ() read — A6) so its keep/drop guarantee is falsifiably
// testable. The output is sorted for determinism.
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
// shell (e.g. `LC_x; echo PWNED`). envAllowed rejects any non-conforming key so the mirrored set
// is made up exclusively of POSIX-valid names, whatever the denylist keeps.
var posixEnvName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// denyEnvNames is the exact-name half of the env denylist (operator-tunable). It drops shell/runtime
// bookkeeping (so the tool image's own login-shell PATH wins) and toolchain-poisoning vars (loaders,
// per-language module/lib paths, language homes, CA-bundle overrides) that would make a mirrored
// dev-container value override the tool image's own toolchain. The k8s service-link family is denied
// by pattern in envDenied. HOME is deliberately NOT here — it always crosses.
var denyEnvNames = map[string]struct{}{
	// shell/runtime bookkeeping
	"PATH": {}, "PWD": {}, "OLDPWD": {}, "SHLVL": {}, "_": {}, "HOSTNAME": {},
	// toolchain poisoners
	"LD_LIBRARY_PATH": {}, "LD_PRELOAD": {},
	"PYTHONPATH": {}, "PYTHONHOME": {}, "VIRTUAL_ENV": {}, "CONDA_PREFIX": {},
	"NODE_OPTIONS": {}, "NODE_PATH": {}, "GEM_HOME": {}, "GEM_PATH": {},
	"PERL5LIB": {}, "CLASSPATH": {}, "PKG_CONFIG_PATH": {},
	// language homes — a dev-container value points a DIFFERENT tool image's toolchain at a root that
	// does not exist there (Go / Java / Rust / Maven).
	"GOROOT": {}, "GOPATH": {}, "JAVA_HOME": {}, "CARGO_HOME": {}, "RUSTUP_HOME": {}, "MAVEN_HOME": {},
	"SSL_CERT_FILE": {}, "SSL_CERT_DIR": {}, "REQUESTS_CA_BUNDLE": {},
	"CURL_CA_BUNDLE": {}, "NODE_EXTRA_CA_CERTS": {}, "GIT_SSL_CAINFO": {},
}

// kubecoderEnvPrefix is the KUBECODER_* platform-block namespace the controller projects onto every
// tool sidecar natively (slice 088). cexec never mirrors a KUBECODER_* var: the kubelet-set value is
// authoritative and unspoofable, so a mirrored copy would only export-shadow it. The exclusion is a
// PREFIX rule (MY_KUBECODER_THING still crosses) and a layer ABOVE the denylist, not a denylist entry
// — the denylist applies to the carried-over ambient layer, not to the platform layer.
const kubecoderEnvPrefix = "KUBECODER_"

// envAllowed reports whether an env key crosses into the tool image: a valid POSIX name that is
// neither a KUBECODER_* platform var nor denied. The POSIX-name guard runs FIRST — a malformed name
// can never be a legitimate mirror and, emitted raw into an `export` statement, would inject shell
// (R5/D031) — so it gates every key ahead of the prefix exclusion and the denylist alike.
func envAllowed(key string) bool {
	if !posixEnvName.MatchString(key) {
		return false
	}
	if strings.HasPrefix(key, kubecoderEnvPrefix) {
		return false
	}
	return !envDenied(key)
}

// envDenied reports whether an env key is on the curated denylist: an exact bookkeeping/poisoner
// name (denyEnvNames) or a member of the k8s service-link family — the `KUBERNETES_` prefix or a
// `_SERVICE_` / `_PORT` substring (moot post-040's enableServiceLinks:false, retained for
// completeness). The `_PORT`/`_SERVICE_` substrings can over-match a legitimate user var (e.g.
// MY_APP_PORT); accepted — it mirrors k8s service-link naming and the set is operator-tunable.
func envDenied(key string) bool {
	if _, ok := denyEnvNames[key]; ok {
		return true
	}
	if strings.HasPrefix(key, "KUBERNETES_") {
		return true
	}
	if strings.Contains(key, "_SERVICE_") {
		return true
	}
	return strings.Contains(key, "_PORT")
}

// preflightTimeout bounds the on-connect probe so a wedged target/API server cannot hang cexec
// indefinitely before the real command runs. The probe is a single cheap non-TTY round-trip, so 5s
// is generous headroom for a healthy API server + container while still bounding a wedged one; on
// timeout (like any probe error) preflight takes the advisory path (warn + proceed). It is a var,
// not a const, so a test can shrink it and drive the timeout→advisory branch without a real wait.
var preflightTimeout = 5 * time.Second

// preflightResult is the parsed verdict of the probe's CEXEC_PF sentinel lines. A Checked=false
// field means the probe emitted no line for that signal → no verdict (safe default: no warning, no
// hard error).
type preflightResult struct {
	passwdChecked, passwdOK   bool
	homeChecked, homeOK       bool
	wrapperChecked, wrapperOK bool
}

// probeBody builds the single preflight probe body (WK-04), run under the same per-tool login shell
// as the real command via `<shell> -lc`. Its export prefix carries HOME ALONE (not the real
// command's full mirror): that is all the three signals need, and narrowing keeps every
// secret-bearing mirrored value (GH_TOKEN, catalog vars) out of this purely diagnostic command line.
// It then emits one `CEXEC_PF <name> <status>` sentinel line per signal so cexec ignores any
// profile.d noise:
//   - passwd: `getent passwd "$(id -u)"` — the env-independent shell proxy for getpwuid (the
//     `I have no name!` case); needs no mirrored var;
//   - home: touch+rm a temp file under the EFFECTIVE $HOME (self-cleaning, gated on touch success) —
//     the sole reason the prefix carries HOME;
//   - wrapper (only when a wrapper is declared): `command -v -- <argv0>` resolves against the
//     login-shell PATH (the mirror forwards no PATH to either run, so resolution matches the real
//     run — succeeds for an absolute path OR a PATH-resolved executable). argv0 is single-quote-escaped.
func probeBody(envPrefix, wrapperArgv0 string) string {
	var b strings.Builder
	b.WriteString(envPrefix)
	b.WriteString(`if [ -n "$(getent passwd "$(id -u)" 2>/dev/null)" ]; then echo 'CEXEC_PF passwd ok'; else echo 'CEXEC_PF passwd missing'; fi; `)
	b.WriteString(`if [ -n "$HOME" ] && (t="$HOME/.cexec-preflight.$$"; touch "$t" 2>/dev/null && rm -f "$t"); then echo 'CEXEC_PF home ok'; else echo 'CEXEC_PF home bad'; fi;`)
	if wrapperArgv0 != "" {
		b.WriteString(` if command -v -- `)
		b.WriteString(shellSingleQuote(wrapperArgv0))
		b.WriteString(` >/dev/null 2>&1; then echo 'CEXEC_PF wrapper ok'; else echo 'CEXEC_PF wrapper missing'; fi;`)
	}
	return b.String()
}

// parseProbe scans the probe stdout for `CEXEC_PF <name> <status>` sentinel lines and folds them
// into a preflightResult, ignoring every other line (profile.d noise). A signal with no line stays
// Checked=false.
func parseProbe(stdout string) preflightResult {
	var res preflightResult
	for _, line := range strings.Split(stdout, "\n") {
		f := strings.Fields(line)
		if len(f) != 3 || f[0] != "CEXEC_PF" {
			continue
		}
		ok := f[2] == "ok"
		switch f[1] {
		case "passwd":
			res.passwdChecked, res.passwdOK = true, ok
		case "home":
			res.homeChecked, res.homeOK = true, ok
		case "wrapper":
			res.wrapperChecked, res.wrapperOK = true, ok
		}
	}
	return res
}

// interpretPreflight is the pure warn-vs-hard-error POLICY over a preflightResult (WK-04). It warns
// (non-fatal) on a missing passwd entry and on an unwritable/unset HOME, and hard-errors ONLY when a
// wrapper is declared and the probe confirmed its argv0 is unresolvable. Every other case (unchecked
// signals, healthy signals, a wrapper verdict with no declared wrapper) yields nothing. When
// skipParity is set (a tool that declares its parity gaps are expected — e.g. the near-scratch kaniko
// toolchain, IC-02) the two parity WARNINGS are muted; the wrapper hard error is NEVER muted (a
// declared-but-unresolvable wrapper is a real breakage, not a false positive).
func interpretPreflight(res preflightResult, wrapper []string, container string, skipParity bool) (warnings []string, hardErr string) {
	if !skipParity {
		if res.passwdChecked && !res.passwdOK {
			warnings = append(warnings, fmt.Sprintf(`uid has no passwd entry ("I have no name!") in %s; use an Ubuntu-based image or add a uid-1000 user`, container))
		}
		if res.homeChecked && !res.homeOK {
			warnings = append(warnings, fmt.Sprintf("HOME is unset or not writable in %s; some tools may fail", container))
		}
	}
	if len(wrapper) > 0 && res.wrapperChecked && !res.wrapperOK {
		hardErr = fmt.Sprintf("activation wrapper %q for tool %q not found or not executable", wrapper[0], container)
	}
	return warnings, hardErr
}

// homeEnv returns the mirrored HOME pair ("HOME=…") as a one-element slice, or nil when the mirror
// carries no HOME. It is the ONLY var the preflight probe exports (its home-writability check reads
// $HOME); the probe deliberately does NOT inherit the real command's full mirror, so no
// secret-bearing value (GH_TOKEN, catalog vars) is written into the diagnostic probe command line.
// When HOME is absent from the mirror the real command exports no HOME either, so the two still agree.
func homeEnv(envVars []string) []string {
	for _, kv := range envVars {
		if strings.HasPrefix(kv, "HOME=") {
			return []string{kv}
		}
	}
	return nil
}

// preflight runs the on-connect probe and applies the pure interpretation (WK-04). It returns
// (exitSetup, true) to STOP the run before the real exec on a declared-wrapper hard error; otherwise
// (0, false) to proceed. The probe round-trip ALWAYS runs (it verifies a declared wrapper) even for a
// skip-parity tool; act.SkipParityChecks only mutes the passwd/HOME warnings inside interpretPreflight.
// A probe-transport failure (including the bounded-timeout deadline) is advisory: it warns and
// proceeds so a diagnostic probe can never mask or pre-empt the real command's own error (never gated
// by skip-parity) — and, when a wrapper was declared, the warning states the wrapper was NOT verified
// so a subsequent `command not found` (127) isn't mistaken for a preflight miss.
func preflight(ctx context.Context, d Deps, plan ExecPlan, act toolActivation) (code int, stop bool) {
	envPrefix := exportPrefix(homeEnv(plan.EnvVars))
	var argv0 string
	if len(act.Wrapper) > 0 {
		argv0 = act.Wrapper[0]
	}
	body := probeBody(envPrefix, argv0)

	probeCtx, cancel := context.WithTimeout(ctx, preflightTimeout)
	defer cancel()

	out, err := d.Probe(probeCtx, ProbeRequest{
		Namespace: plan.Namespace,
		Pod:       plan.Pod,
		Container: plan.Container,
		Command:   []string{act.Shell, "-lc", body},
	})
	if err != nil {
		if len(act.Wrapper) > 0 {
			fmt.Fprintf(d.Err, "cexec: preflight probe could not run (continuing) — the activation wrapper %q for tool %q was NOT verified: %v\n", act.Wrapper[0], plan.Container, err)
		} else {
			fmt.Fprintln(d.Err, "cexec: preflight probe could not run (continuing):", err)
		}
		return 0, false
	}

	warnings, hardErr := interpretPreflight(parseProbe(out), act.Wrapper, plan.Container, act.SkipParityChecks)
	for _, w := range warnings {
		fmt.Fprintln(d.Err, "cexec:", w)
	}
	if hardErr != "" {
		fmt.Fprintln(d.Err, "cexec:", hardErr)
		return exitSetup, true
	}
	return 0, false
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
