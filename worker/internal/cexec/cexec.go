// Package cexec is the testable decision logic for the worker binary's `cexec <container> <cmd…>`
// subcommand: it runs a command in a sibling container of the SAME env pod over that container's
// **exec socket**, served by the in-pod exec daemon (internal/execsock). Nothing here touches the
// Kubernetes API server: the transport is a unix socket on a volume both containers mount, so a
// container is reachable exactly when it carries a daemon, and naming one that does not is a usage
// error rather than an opaque transport failure.
//
// cexec is a short-lived foreground CLI command of the worker binary (like sessioncli's
// `session` subcommands), never part of the worker server's lifecycle. It discovers everything it
// needs from the per-tool activation channel the controller projects (D117/IC-02): the target's
// socket path, its activation wrapper and its skip-parity flag.
//
// Every external effect is an injectable seam on Deps; production wires the real transport (the
// socket round-trip, the pty master copy, SIGWINCH, and local raw-mode) in NewDeps (seams.go).
// Everything that BUILDS the request and MAPS its result is a pure function tested with fakes.
//
// cexec mirrors its invocation environment into the tool image minus the KUBECODER_* platform block
// and a curated denylist (forwardEnv): shell/runtime bookkeeping, k8s service-links, and
// toolchain-poisoning vars are dropped, HOME is kept, and GH_TOKEN + catalog vars still cross
// (accepted, R1/D-7 — D031 isolation is retired for tool sidecars). The KUBECODER_* platform vars
// are dropped because the controller projects them onto every tool sidecar natively (slice 088), so
// a mirrored copy would only shadow the container's own authoritative value. The mirror and the
// working directory travel as REQUEST FIELDS the daemon applies natively — the mirror as a layer
// over the target container's own environment — so no mirrored value is ever rendered into shell
// text or reaches the tool process's argv.
//
// The remote command runs under `bash -lc` in every tool container, with the caller's argv
// single-quote-escaped into the `-lc` body so the remote shell re-parses it back to EXACTLY the
// argv cexec was given (argv-exact, like kubectl exec — D214; expansion happens in the caller's
// shell, and `sh -c '…'` is the explicit route to remote shell features). When the target container
// declares an activation wrapper it is prepended to the remote command, and a cheap on-connect
// probe warns on parity gaps and hard-errors on a broken declared wrapper (slice 055 / D117); a
// tool may carry a skip-parity flag that mutes the passwd/HOME parity warnings — the wrapper hard
// error is never muted (slice 073).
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

	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// Exit codes (A4):
//   - exitStart (1): the daemon could not START the command — a working directory that does not
//     exist in the target, or a container with no `bash`. Under the old transport the cwd travelled
//     as a `cd '<t>' && …` clause, so a missing directory failed INSIDE the remote shell and
//     surfaced as an ordinary remote command failure; applying it natively must not re-class it as
//     cexec's own setup family.
//   - exitTransport (125): the socket transport failed. Distinguished from a remote non-zero by a
//     cexec-injected stderr line, not the code alone. There are two such lines: one for a tool that
//     was never reached, one for a connection lost after the command started.
//   - exitSetup (255): cexec's own setup / usage error (bad args, the A3 mutual-exclusion violations,
//     a tool this environment does not have, an activation channel that cannot be read, a declared
//     activation wrapper the preflight cannot resolve, or a request the daemon refuses).
//   - otherwise the remote command's exit code is passed through verbatim, and a signal-killed remote
//     command reports 128+N the way a shell does.
const (
	exitStart     = 1
	exitTransport = 125
	exitSetup     = 255
)

// TermState describes the local terminals for the PTY decision (injected, pure-testable).
type TermState struct {
	StdinTTY  bool
	StdoutTTY bool
}

// ExecPlan is the fully-resolved request the exec seam runs. It is the pure output of Run's
// decision logic and the sole input the production transport consumes.
type ExecPlan struct {
	Container string   // the target sibling container (named in diagnostics)
	Socket    string   // the target's exec socket, resolved from the activation channel
	Command   []string // always ["bash","-lc", <assembled body>]; there is no ["bash","-l"] variant
	// Dir is the mirrored working directory, applied NATIVELY by the daemon (the retired transport
	// carried it as a `cd '<t>' && …` clause inside the body).
	Dir string
	// Env is the mirrored "K=V" env pairs — the invocation environment minus the KUBECODER_* platform
	// block and the curated denylist (see forwardEnv), always including HOME and the surviving secrets
	// (GH_TOKEN, catalog vars — accepted, R1/D-7). The daemon applies them natively as a LAYER over
	// the target container's own environment, so the container's PATH, its kubelet-set KUBECODER_*
	// block and its image/catalog vars all keep arriving natively.
	Env   []string
	Stdin bool // attach the caller's own stdin (a PTY, or a piped command); FALSE for -s (stdin already consumed)
	TTY   bool // the PTY decision result (also gates local raw mode — V15)
	// Sandbox is the write scope of the boxed session cexec runs in, read from its environment
	// (sandbox.ScopeEnvVar); nil outside one. It crosses as a request field, since the mirror drops
	// the whole KUBECODER_ prefix, and the daemon runs the command inside it.
	Sandbox *sandbox.Scope
}

// ProbeRequest is the fully-resolved on-connect preflight probe the Probe seam runs: ONE non-TTY,
// no-stdin round-trip in the target container whose captured stdout the pure interpreter reads
// (slice 055 / WK-04). Command is always ["bash","-lc", <probe body>], under the same login shell as
// the real command; Env carries HOME alone. It runs in the container's own working directory — the
// probe checks the environment, not the caller's cwd.
type ProbeRequest struct {
	Socket  string
	Command []string
	Env     []string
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
	// {execSocket, skipParityChecks, activationWrapper} the controller writes for every tool.
	// ok=false => the file is absent or unreadable, so the environment can say nothing about which
	// tools it has (255). ok=true => return the raw JSON bytes to parse; a parse failure (including
	// an empty/0-byte file, or an old array-form value) is also a 255, under its own message — the
	// environment wrote something cexec cannot read. It is a seam so the pure
	// resolveActivation/parseActivation logic is fakeable with no filesystem.
	Activation func() (data []byte, ok bool)

	// EnvConfigLoads reports whether this env's mounted env.json loads through the worker's own
	// strict config loader. It is the probe that separates the two unreadable-activation arms: false
	// means `kc env restart` answers `cannot load env config`, so that advice is dead and the message
	// must not carry it. A file that READS but does not parse never consults it: that arm is the
	// environment writing something cexec cannot read.
	EnvConfigLoads func() bool

	// Probe runs the on-connect preflight body as ONE non-TTY, no-stdin round-trip in the target
	// container and returns captured stdout. A non-nil err is a probe failure, treated as advisory
	// (warn + proceed to the real command). Distinct from Exec so tests assert the probe request
	// separately from the real command.
	Probe func(ctx context.Context, req ProbeRequest) (stdout string, err error)

	// Pwd / Home / RuntimeDir are the local working directory, the home dir and the user's
	// /run/user/<uid> for the cwd-mirror decision.
	Pwd        string
	Home       string
	RuntimeDir string

	// Exec runs the resolved ExecPlan over the target's exec socket: it passes the caller's own
	// stdio descriptors (or, for a terminal, takes the pty master back and owns local raw mode,
	// SIGWINCH and the copy), and returns the command's final status. A *execsock.Failure means the
	// daemon refused the request or could not start the command; a *ConnectionLost means the socket
	// failed after the daemon answered that the command had started; any other error is a socket
	// transport failure before that answer.
	Exec func(plan ExecPlan) (execsock.Status, error)
}

// ConnectionLost is the Exec seam's error for a socket that failed after the daemon answered that
// the command had started. It wraps the error the read of the final status returned.
type ConnectionLost struct{ Err error }

func (e *ConnectionLost) Error() string { return e.Err.Error() }
func (e *ConnectionLost) Unwrap() error { return e.Err }

// Run is the cexec entrypoint: it parses the grammar, resolves the target's activation, builds the
// exec plan, runs it via the seam, and maps the result to a process exit code. It NEVER calls
// os.Exit — the code is returned up to main so the seam's deferred terminal-restore (V15) always
// runs first.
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
		// inside it would print twice under `kc help cexec` (slice 084). Its URL comes from the pod
		// environment cexec is already handed (slice 201), so it is empty — no pointer at all — when
		// the pod carries none.
		if errors.Is(err, errHelp) {
			fmt.Fprintln(d.Out, Usage())
			fmt.Fprint(d.Out, manual.Footer(d.Env[manual.EnvVar]))
			return 0
		}
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	// Resolve the target's activation — its exec socket, the skip-parity flag, and the activation
	// wrapper (D117/IC-02). Both of R1's cases are setup errors (255) surfaced before anything runs
	// (A4): an environment that cannot say which tools it has, and a name it does not have.
	act, err := resolveActivation(d, inv.Container)
	if err != nil {
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	plan, err := buildPlan(d, inv, act)
	if err != nil {
		fmt.Fprintln(d.Err, "cexec:", err)
		return exitSetup
	}

	// On-connect preflight (WK-04): warn on parity gaps, hard-error (nothing runs) on a broken
	// declared wrapper. A skip-parity tool mutes only the passwd/HOME warnings; the wrapper hard
	// error still fires. It owns the only context in the run — its own bound, cancelled on every path
	// out of preflight, so a wedged probe cannot outlive it.
	if code, stop := preflight(context.Background(), d, plan, act); stop {
		return code
	}

	st, execErr := d.Exec(plan)
	return mapExit(d, plan, st, execErr)
}

// watchTerminatingSignal is the pure signal→cleanup POLICY for an interactive raw-mode session
// (the testable half of the V15/A7 signal guard — A6 keeps the real os/signal + term.Restore +
// os.Exit wiring in seams.go). It blocks until EITHER the session ends normally (done closes —
// the normal/error return path the deferred restore already covers) OR a terminating signal
// arrives. On a signal it runs cleanup (restore the local terminal + close the exec session, which
// kills the remote process group) and then exit(sig); on done first it returns having done NEITHER.
// It services at most one event, so cleanup/exit fire at most once.
func watchTerminatingSignal(sigCh <-chan os.Signal, done <-chan struct{}, cleanup func(), exit func(os.Signal)) {
	select {
	case <-done:
		return
	case sig := <-sigCh:
		cleanup()
		exit(sig)
	}
}

// buildPlan assembles the ExecPlan from a parsed Invocation + the resolved activation: it decides
// the PTY, mirrors the cwd (warning to stderr on a dev-only path), reads the -s script when present,
// assembles the `bash -lc` body (prepending the resolved activation wrapper, if any), and filters
// the env denylist. Pure but for the -s stdin read.
//
// The cwd and the mirrored environment do NOT enter the body: they are request fields the daemon
// applies natively, which is what keeps every mirrored value off the tool process's argv.
func buildPlan(d Deps, inv Invocation, act toolActivation) (ExecPlan, error) {
	pty := decidePTY(inv.PTYForce, d.Term(), inv.ScriptStdin)

	dir, warn := decideCwd(d.Pwd, d.Home, d.RuntimeDir, inv.Container)
	if warn != "" {
		fmt.Fprintln(d.Err, "cexec:", warn)
	}

	body, attachStdin, err := assembleBody(d, inv, act)
	if err != nil {
		return ExecPlan{}, err
	}

	scope, err := sessionScope(d.Env)
	if err != nil {
		return ExecPlan{}, err
	}

	return ExecPlan{
		Container: inv.Container,
		Socket:    act.Socket,
		Command:   []string{loginShell, "-lc", body},
		Dir:       dir,
		Env:       forwardEnv(d.Env),
		Stdin:     attachStdin,
		TTY:       pty,
		Sandbox:   scope,
	}, nil
}

// sessionScope is the write scope a boxed session's environment carries, nil when it carries none.
// A value that does not parse is refused rather than taken for no scope.
func sessionScope(env map[string]string) (*sandbox.Scope, error) {
	raw, ok := env[sandbox.ScopeEnvVar]
	if !ok {
		return nil, nil
	}
	var scope sandbox.Scope
	if err := json.Unmarshal([]byte(raw), &scope); err != nil {
		return nil, fmt.Errorf("%s does not hold a sandbox scope: %w", sandbox.ScopeEnvVar, err)
	}
	return &scope, nil
}

// heredocSentinel terminates the -s script's quoted heredoc when an activation wrapper wraps it.
// The heredoc is single-quoted (`<<'…'`) so the script is passed VERBATIM with no expansion; the
// only failure mode is a script line EXACTLY equal to this token terminating the heredoc early, so
// the token is chosen unlikely enough to make that effectively impossible.
const heredocSentinel = "__CEXEC_ACTIVATION_HEREDOC__"

// assembleBody builds the `bash -lc` body and reports whether the caller's own stdin must be
// attached. act carries the activation-wrapper argv (nil when none is declared). The body carries
// the command and nothing else: the working directory and the mirrored environment are request
// fields the daemon applies before the shell starts, so the login profile and the wrapper's
// activation still run ahead of the command.
//
//   - Command form: `<wrapper…> <quoted argv…>` — each RemoteArgv element is single-quote-escaped
//     then joined (quoteArgv), so the remote shell re-parses the clause back to exactly the caller's
//     argv (D214).
//   - -s script form, no wrapper: the script verbatim.
//   - -s script form, wrapper: `<wrapper…> bash -s <<'SENTINEL'\n<script>\nSENTINEL` — the wrapper
//     wraps an inner `bash -s` (non-login) fed the script through a quoted heredoc, so stdin stays
//     unattached and the script is passed verbatim; the trailing `\n<sentinel>` always puts the
//     terminator on its own line regardless of whether the script ends in a newline. The inner shell
//     token is written LITERALLY/UNQUOTED (the login property is delivered by the outer `bash -lc`).
//
// Each wrapper argv element is single-quote-escaped then joined (A5/V28), so an element carrying a
// space or a metacharacter keeps its argv boundary and cannot inject shell across the
// author-supplied-image boundary the feature polices (R5/D031).
func assembleBody(d Deps, inv Invocation, act toolActivation) (body string, attachStdin bool, err error) {
	wp := wrapperPrefix(act.Wrapper)
	if inv.ScriptStdin {
		script, err := io.ReadAll(d.Stdin)
		if err != nil {
			return "", false, fmt.Errorf("cannot read script from stdin: %w", err)
		}
		if wp == "" {
			return string(script), false, nil
		}
		return wp + loginShell + " -s <<'" + heredocSentinel + "'\n" + string(script) + "\n" + heredocSentinel, false, nil
	}
	return wp + quoteArgv(inv.RemoteArgv), true, nil
}

// quoteArgv renders the remote command argv as a single shell clause, single-quote-escaping each
// element then joining (the same A5/V28 rule as wrapperPrefix): the remote login shell re-parses
// the clause back to EXACTLY the argv the caller passed — argv boundaries, embedded quotes,
// newlines, and empty-string elements all survive the round-trip. This is what makes
// `cexec tool sh -c 'exit 7'` run `sh -c 'exit 7'` remotely instead of collapsing (D214).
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

// loginShell is the login shell EVERY tool container's command runs under. It is not negotiable and
// not per-tool: a toolchain image that cannot supply `bash` is not a cexec target (a container with
// no `bash` fails to start the command, exitStart).
const loginShell = "bash"

// activationEntry is the RAW per-tool object parsed from the tool-activation channel value (IC-02) —
// the controller writes exactly these key spellings (`execSocket` / `skipParityChecks` /
// `activationWrapper`) for EVERY tool it composes a daemon into. It is NOT a wire type (no codegen).
// Its zero value (an absent container key) carries no socket, which is what makes an unknown or
// daemon-less container an unreachable target. The parse is non-strict, so a key an older composer
// still writes is ignored rather than an error.
type activationEntry struct {
	ExecSocket        string   `json:"execSocket"`
	SkipParityChecks  bool     `json:"skipParityChecks"`
	ActivationWrapper []string `json:"activationWrapper,omitempty"`
}

// toolActivation is the RESOLVED per-tool activation the rest of cexec consumes: the exec socket to
// dial, the skip-parity flag, and the wrapper argv (nil when none is declared).
type toolActivation struct {
	Socket           string
	SkipParityChecks bool
	Wrapper          []string
}

// resolveActivation reads the activation seam and resolves the target tool's activation into a
// toolActivation (D117/IC-02). Every failure is a non-nil error the caller maps to a setup exit
// (255).
//
// An activation channel that cannot be read says nothing about the name the caller typed, so it is
// the environment's fault and not a wrong name — but WHICH fault is what the operator needs, so the
// three shapes get three messages: read-but-unparseable (the environment wrote something cexec
// cannot read), unreadable while env.json still loads (a partial projection), and unreadable with
// env.json not loading either (nothing in here can repair it, so no in-env command is offered). A
// channel that reads and parses but does not carry the name is the other answer: this environment
// does not have that tool. The socket IS reachability, so an entry carrying no socket is the same
// answer as no entry.
func resolveActivation(d Deps, container string) (toolActivation, error) {
	data, ok := d.Activation()
	if !ok {
		if !d.EnvConfigLoads() {
			return toolActivation{}, environmentCannotAnswerOrRepairItself(container)
		}
		return toolActivation{}, environmentCannotAnswer(container)
	}
	m, err := parseActivation(data)
	if err != nil {
		return toolActivation{}, environmentWroteUnreadableTools(container)
	}
	e := m[container]
	if e.ExecSocket == "" {
		return toolActivation{}, toolNotAvailable(container, toolNames(m))
	}
	return toolActivation{
		Socket:           e.ExecSocket,
		SkipParityChecks: e.SkipParityChecks,
		Wrapper:          e.ActivationWrapper,
	}, nil
}

// Containers lists the exec-reachable container names in this pod — the usable tools of the same
// controller-projected activation map resolveActivation resolves against — sorted, with ok=false for
// every way the read can fail (absent, unreadable or malformed file). It exists for shell completion
// (slice 091), which needs the whole map rather than one container's entry.
//
// It is a HINT, not the reachability contract: the map holds only tool sidecars, so a service
// sidecar is absent from the list yet still rejected by exactly the same resolveActivation it always
// was. Nothing about what cexec accepts is derived from this.
func Containers(d Deps) ([]string, bool) {
	data, ok := d.Activation()
	if !ok {
		return nil, false
	}
	m, err := parseActivation(data)
	if err != nil {
		return nil, false
	}
	return toolNames(m), true
}

// toolNames is the activation map's usable tool names, sorted. It is shared by Containers and by the
// not-available message, so the names cexec offers to complete are exactly the names it will run —
// which is why an entry carrying no socket is skipped rather than listed as available beside the
// refusal that names it.
func toolNames(m map[string]activationEntry) []string {
	out := make([]string, 0, len(m))
	for name, e := range m {
		if e.ExecSocket != "" {
			out = append(out, name)
		}
	}
	sort.Strings(out)
	return out
}

// environmentCannotAnswer is the arm where cexec could not read the environment's tool list at all
// while env.json still loads — a partial projection. The controller writes that channel for every
// tool it composes, so a channel cexec cannot read tells it nothing about the name it was given: the
// honest reading is a broken environment holding a tool that ought to be there, not a name that is
// wrong. `kc env restart` resolves its env id through the same loader the probe just ran, so it is
// not the dead advice #591 names.
func environmentCannotAnswer(tool string) error {
	return fmt.Errorf("this environment cannot report which tools it has, so %q cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`", tool)
}

// environmentWroteUnreadableTools is the arm where the tool list was READ but could not be parsed —
// malformed, 0-byte, or an old array-form value. It is the distinction #592 asks for: the operator
// can tell the environment writing garbage from the list not being there at all, in cexec's own
// vocabulary. The decoder's own error is deliberately NOT carried: it would name the internals the
// slice-143 bar (assertNoInternalNouns) keeps out of cexec's user-facing text. env.json is unaffected
// by this fault, so the advice is not dead here.
func environmentWroteUnreadableTools(tool string) error {
	return fmt.Errorf("this environment wrote a list of its tools that cannot be read, so %q cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`", tool)
}

// environmentCannotAnswerOrRepairItself is the arm where neither the tool list nor env.json can be
// read, so `kc env restart` would answer `cannot load env config` and the advice is dead (#591). It
// therefore offers no command and names no replacement surface — the operator works out the route.
// It also asserts NO physical cause: a present, healthy env.json carrying a key this worker binary
// does not know fails the strict decode too, and the message stays true under that skew because it
// claims only what can and cannot be done from inside this environment.
func environmentCannotAnswerOrRepairItself(tool string) error {
	return fmt.Errorf("this environment cannot report which tools it has, so %q cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — and this environment cannot be restarted from inside itself, so the fault has to be repaired from outside it", tool)
}

// toolNotAvailable is R1's second case: the environment answered and this name is not among its
// tools. It names the tools that ARE available (free — the same map, already read) and carries the
// restart hint unconditionally, which is what covers the user who added a tool to the manifest and
// has not applied it yet. It deliberately does NOT explain how to add one (the card): the likely
// cause is a typo, and a user who needs that knows where to look.
func toolNotAvailable(tool string, available []string) error {
	have := "it has no tools at all"
	if len(available) > 0 {
		have = "the tools it has are: " + strings.Join(available, ", ")
	}
	return fmt.Errorf("tool %q is not available in this environment; %s; if you just added it to .kubecoder/config.yaml, run `kc env restart` to apply it", tool, have)
}

// parseActivation parses the controller-projected activation JSON into the in-process
// {"<container>": <activationEntry>} map (IC-02; NOT a wire type — no codegen). The per-tool value is
// the object {execSocket, skipParityChecks, activationWrapper} the controller writes for every
// tool. It is a pure helper so the parse/error behaviour is fakeable. An empty or 0-byte input is
// malformed JSON and returns an error (fail loud): the controller always writes at least `{}`, so a
// present-but-empty file is only ever a controller/mount bug (A4 / plan-review Minor-5). This is a
// full clean break — an old array-form per-tool value now fails to parse (a type error → 255), no
// dual-format tolerance.
func parseActivation(data []byte) (map[string]activationEntry, error) {
	var m map[string]activationEntry
	if err := json.Unmarshal(data, &m); err != nil {
		return nil, fmt.Errorf("malformed tool-activation JSON: %w", err)
	}
	return m, nil
}

// shellSingleQuote wraps s in single quotes, escaping embedded single quotes the POSIX way
// ('\”) so the value is passed to the remote shell literally.
func shellSingleQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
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

// decideCwd mirrors the local cwd into the remote command (valid because /work, home, /tmp and
// /run/user/<uid> are identical paths both sides — the last two the pod's shared runtime emptyDirs).
// A pwd under any of them is mirrored verbatim with no warning; otherwise it is a dev-container-only
// path, so it falls back to home and returns a stderr warning — the command degrades, it never fails
// (R4/WK-04). The target FS is not probed (best-effort prefix check; mirror correctness rests on the
// identical-path premise).
func decideCwd(pwd, home, runtimeDir, container string) (target, warn string) {
	for _, base := range []string{"/work", home, "/tmp", runtimeDir} {
		if underPath(pwd, base) {
			return pwd, ""
		}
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
// (slice 088), so a mirrored copy would only shadow the container's own authoritative value. A
// malformed key name is dropped by the POSIX-name guard BEFORE both the prefix exclusion and the
// denylist. It is a pure function over an INJECTED map (never a direct os.Environ() read — A6) so
// its keep/drop guarantee is falsifiably testable. The output is sorted for determinism.
//
// What crosses is a LAYER, not the child's whole environment: the daemon applies it over the target
// container's own, so the denied PATH, the kubelet-set KUBECODER_* block and every image- or
// catalog-declared variable keep arriving natively.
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
// legitimate var to forward. envAllowed rejects any non-conforming key so the mirrored set is made
// up exclusively of POSIX-valid names, whatever the denylist keeps — mirror MEMBERSHIP is unchanged
// by the transport swap even though nothing renders a name into shell text any more.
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
// can never be a legitimate mirror — so it gates every key ahead of the prefix exclusion and the
// denylist alike.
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

// preflightTimeout bounds the on-connect probe so a wedged target cannot hang cexec indefinitely
// before the real command runs. The probe is a single cheap non-TTY round-trip, so 5s is generous
// headroom for a healthy container while still bounding a wedged one; on timeout (like any probe
// error) preflight takes the advisory path (warn + proceed). It is a var, not a const, so a test can
// shrink it and drive the timeout→advisory branch without a real wait.
var preflightTimeout = 5 * time.Second

// preflightResult is the parsed verdict of the probe's CEXEC_PF sentinel lines. A Checked=false
// field means the probe emitted no line for that signal → no verdict (safe default: no warning, no
// hard error).
type preflightResult struct {
	passwdChecked, passwdOK   bool
	homeChecked, homeOK       bool
	wrapperChecked, wrapperOK bool
}

// probeBody builds the single preflight probe body (WK-04), run under the same `bash -lc` as the
// real command. It carries no environment of its own: the probe's request carries HOME ALONE (not
// the real command's full mirror), which is all the three signals need and keeps every
// secret-bearing mirrored value out of the diagnostic round-trip. The body emits one
// `CEXEC_PF <name> <status>` sentinel line per signal so cexec ignores any profile.d noise:
//   - passwd: `getent passwd "$(id -u)"` — the env-independent shell proxy for getpwuid (the
//     `I have no name!` case); needs no mirrored var;
//   - home: touch+rm a temp file under the EFFECTIVE $HOME (self-cleaning, gated on touch success) —
//     the sole reason the request carries HOME;
//   - wrapper (only when a wrapper is declared): `command -v -- <argv0>` resolves against the
//     login-shell PATH (the mirror forwards no PATH to either run, so resolution matches the real
//     run — succeeds for an absolute path OR a PATH-resolved executable). argv0 is single-quote-escaped.
func probeBody(wrapperArgv0 string) string {
	var b strings.Builder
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
// skipParity is set (a tool that declares its parity gaps are expected — e.g. a near-scratch image we
// do not control, IC-02) the two parity WARNINGS are muted; the wrapper hard error is NEVER muted (a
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
// carries no HOME. It is the ONLY var the preflight probe's request carries (its home-writability
// check reads $HOME); the probe deliberately does NOT inherit the real command's full mirror, so no
// secret-bearing value (GH_TOKEN, catalog vars) rides the diagnostic round-trip. When HOME is absent
// from the mirror the real command carries none either, so the two still agree.
func homeEnv(envVars []string) []string {
	for _, kv := range envVars {
		if strings.HasPrefix(kv, "HOME=") {
			return []string{kv}
		}
	}
	return nil
}

// preflight runs the on-connect probe and applies the pure interpretation (WK-04). It returns
// (exitSetup, true) to STOP the run before the real command on a declared-wrapper hard error;
// otherwise (0, false) to proceed. The probe round-trip ALWAYS runs (it verifies a declared wrapper)
// even for a skip-parity tool; act.SkipParityChecks only mutes the passwd/HOME warnings inside
// interpretPreflight. A probe failure (including the bounded-timeout deadline) is advisory: it warns
// and proceeds so a diagnostic probe can never mask or pre-empt the real command's own error (never
// gated by skip-parity) — and, when a wrapper was declared, the warning states the wrapper was NOT
// verified so a subsequent `command not found` (127) isn't mistaken for a preflight miss.
func preflight(ctx context.Context, d Deps, plan ExecPlan, act toolActivation) (code int, stop bool) {
	var argv0 string
	if len(act.Wrapper) > 0 {
		argv0 = act.Wrapper[0]
	}

	probeCtx, cancel := context.WithTimeout(ctx, preflightTimeout)
	defer cancel()

	out, err := d.Probe(probeCtx, ProbeRequest{
		Socket:  plan.Socket,
		Command: []string{loginShell, "-lc", probeBody(argv0)},
		Env:     homeEnv(plan.Env),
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

// mapExit maps the exec seam's result to a process exit code (A4). The remote command's status
// passes through VERBATIM — its code (so `cexec c false` → 1), or 128+N when a signal killed it, the
// way a shell reports one. The two daemon-side refusals map apart, which is the whole reason the
// reply carries a reason: a request the daemon REFUSED is cexec's own setup class (255), while a
// command that failed to START — a working directory that does not exist in the target, an
// unresolvable login shell — keeps the remote-command-failure class it had when the cwd travelled as
// a `cd '<t>' && …` clause. Anything else is the socket transport, and gets a distinguishing
// stderr line that separates a 125 from a remote 125: the name resolved, so the tool exists and
// the environment is what failed. Which line is the socket's own phase: a connection lost after
// the command started, or a tool never reached. Neither names a cause: the socket carries none,
// and cexec asks nothing outside the pod for one (D192).
//
// The start-failure line names the container and the working directory cexec asked for: the kernel
// reports a failed chdir as an errno on the EXECUTABLE (`fork/exec /usr/bin/sh: no such file or
// directory`), so the daemon's own reason cannot say which of the two was missing.
func mapExit(d Deps, plan ExecPlan, st execsock.Status, err error) int {
	if err != nil {
		var refused *execsock.Failure
		if errors.As(err, &refused) {
			if refused.Reason == execsock.FailSetup {
				fmt.Fprintf(d.Err, "cexec: the exec daemon in %s refused the request: %s\n", plan.Container, refused.Message)
				return exitSetup
			}
			fmt.Fprintf(d.Err, "cexec: could not start the command in %s (working directory %s): %s\n", plan.Container, plan.Dir, refused.Message)
			return exitStart
		}
		var lost *ConnectionLost
		if errors.As(err, &lost) {
			fmt.Fprintf(d.Err, "cexec: the connection to the %s tool container was lost while the command was running (%v); the loss was abrupt and the command reported no exit status, which is abnormal and needs looking into — run `kc env describe`, which reports a tool container that restarted and why\n", plan.Container, lost.Err)
			return exitTransport
		}
		fmt.Fprintf(d.Err, "cexec: could not reach the %s tool (%v); the tool should be available, so this is a fault in the environment — run `kc env describe`, which reports a tool container that restarted and why, and `kc env restart` if it reports nothing about this tool\n", plan.Container, err)
		return exitTransport
	}
	if st.Signaled {
		return 128 + st.Signal
	}
	return st.Code
}
