package headless

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/fleetmcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// process is a running `claude` subprocess the engine drives for one turn: a raw-stdout line stream,
// a further user message into the open stdin (the worker's nudge, or a sender's message taken into
// the turn), a stdin-close (so the idle process exits at the terminal result), and a kill
// (interrupt/teardown).
type process interface {
	// Lines returns the raw stdout lines (no trailing newline), closed on EOF. The reader DRAINS
	// every complete buffered line per read (the R-047 fix) rather than one line per readiness event.
	Lines() <-chan string
	// WriteEnvelope writes one more stream-json user envelope (userEnvelope, humanEnvelope) into the
	// open stdin.
	WriteEnvelope(envelope []byte) error
	// CloseStdin closes stdin so the still-alive process exits after the terminal result.
	CloseStdin() error
	// Wait waits for the process to exit.
	Wait() error
	// Kill terminates the process (SIGTERM, then SIGKILL after a grace window). It runs in a PID
	// namespace in prod, so the kernel reaps descendants.
	Kill()
}

// spawnFunc spawns `claude`, delivers the one stream-json user envelope on stdin (left OPEN), and
// returns a process handle. A non-nil scope runs it inside the write-scope box, or not at all.
// Injected on the engine so tests supply a scripted process instead of a real binary. ctx
// cancellation kills the process.
type spawnFunc func(ctx context.Context, argv []string, cwd string, env []string, scope *sandbox.Scope, prompt string) (process, error)

// killGrace is how long CloseStdin/Wait waits for a graceful exit before SIGKILL.
const killGrace = 15 * time.Second

// argvOptions are the per-session knobs a turn's argv carries beyond the fixed stream-json preamble.
// The engine fills it from the session state at every spawn, so a create-supplied knob applies to
// every turn rather than the first.
type argvOptions struct {
	resume string
	agent  *string
	model  *string
	effort *string

	// disableSlashCommands and strictMCPConfig have no unset state: false means "do not pass the flag".
	disableSlashCommands bool
	strictMCPConfig      bool

	// enableCrossSessionMessaging has no unset state either, and its polarity is INVERTED: false —
	// the zero value, and what an absent create field means — emits crossSessionRefusalSettings.
	enableCrossSessionMessaging bool

	// boxSettings is a boxed session's `--settings` value (boxSettings), emitted in place of the
	// refusal it already carries; empty for a session run unboxed.
	boxSettings string

	// mcpConfig values are each a path or inline JSON, unvalidated above `claude`. Order and
	// duplicates are preserved.
	mcpConfig []string
}

// crossSessionRefusalSettings is the `--settings` payload a turn carries unless its session was
// created with cross-session messaging enabled. A headless turn always starts with the session's own
// send, so an inbound peer message to an idle `-p` session would start an unsolicited turn nobody
// reads: inbound is refused and ListAgents (peer discovery) denied. `crossSessionInbound` accepts
// exactly accept|hold|refuse and an INVALID value is dropped silently rather than rejected, so a typo
// here disables the protection with nothing red. The deny rule is not bypassed by the
// `--dangerously-skip-permissions` this argv always carries. SendMessage is deliberately NOT denied —
// the same tool serves a session's own resumed sub-agents — so outbound messaging stays soft.
const crossSessionRefusalSettings = `{"crossSessionInbound":"refuse","permissions":{"deny":["ListAgents"]}}`

// buildArgv builds the `claude` command for a turn (port of _build_cmd). `--input-format
// stream-json` is what keeps the process reading stdin instead of exiting after one turn.
// `--include-partial-messages` adds the `stream_event` lines a raw-stream reader renders from; the
// condensed log and the message lines are built without them. `--replay-user-messages` is never
// passed, so stdout never echoes a sent prompt or the worker's nudge.
// reasoningEffort maps to the installed binary's `--effort <level>` flag (verified against
// `claude --help`, /home/ubuntu/.local/bin/claude, 2026-07-11 — the binary has no
// `--reasoning-effort`; the `reasoningEffort` create field / `--reasoning-effort` CLI knob map here).
// Each mcpConfig value emits its own `--mcp-config <value>` pair, and the pairs go LAST so claude's
// variadic parsing of that flag has no following argv entry to swallow.
func buildArgv(opts argvOptions) []string {
	argv := []string{
		"claude",
		"--print",
		"--verbose",
		"--dangerously-skip-permissions",
		"--input-format", "stream-json",
		"--output-format", "stream-json",
		"--include-partial-messages",
	}
	if opts.resume != "" {
		argv = append(argv, "--resume", opts.resume)
	}
	if opts.agent != nil {
		argv = append(argv, "--agent", *opts.agent)
	}
	if opts.model != nil {
		argv = append(argv, "--model", *opts.model)
	}
	if opts.effort != nil {
		argv = append(argv, "--effort", *opts.effort)
	}
	if opts.disableSlashCommands {
		argv = append(argv, "--disable-slash-commands")
	}
	if opts.strictMCPConfig {
		argv = append(argv, "--strict-mcp-config")
	}
	switch {
	case opts.boxSettings != "":
		argv = append(argv, "--settings", opts.boxSettings)
	case !opts.enableCrossSessionMessaging:
		argv = append(argv, "--settings", crossSessionRefusalSettings)
	}
	for _, cfg := range opts.mcpConfig {
		argv = append(argv, "--mcp-config", cfg)
	}
	return argv
}

// claudeCodeVar is the nesting-detection env var claude reads to tell it is running inside Claude
// Code. It is ALWAYS stripped from the spawned env (even an explicit `-e CLAUDECODE=…` pass-through)
// so the nested `claude` looks like a fresh top-level session — stance (b), the functional carve-out
// for this one name.
const claudeCodeVar = "CLAUDECODE"

// envOptions are the per-session knobs a turn's environment carries. Like argvOptions, the engine
// fills it from the session state at every spawn.
type envOptions struct {
	// passthrough is the create-supplied NAME=VALUE list.
	passthrough []string

	// disableFleetAdmin strips the fleet adapter's endpoint and bearer, so a turn of a session that
	// gave the fleet tools up holds no credential to reach the adapter by hand either.
	disableFleetAdmin bool

	// scope is a boxed turn's sandbox.ScopeEnvVar NAME=VALUE entry; empty for a turn run unboxed.
	scope string
}

// buildEnv is the spawned process environment (port of _build_env): the worker's own environment with
// the create-supplied pass-through NAME=VALUE entries merged ON TOP — a pass-through NAME wins over an
// inherited same-name var — de-duplicated so each NAME appears exactly once (Unix getenv resolves the
// FIRST match, so a leftover `NAME=inherited` beside `NAME=passthrough` would invert the precedence).
// CLAUDECODE is always stripped regardless of source, and under disableFleetAdmin so are
// fleetmcp.URLEnvVar and fleetmcp.TokenEnvVar. A boxed turn's scope entry wins over the pass-through
// and the inherited env alike. The pass-through is unrestricted here (no NAME allow/denylist); the
// stripped names are the sole carve-out. Called at every turn's spawn, so the merge is re-applied
// per turn rather than cached.
func buildEnv(opts envOptions) []string {
	stripped := map[string]bool{claudeCodeVar: true}
	if opts.disableFleetAdmin {
		stripped[fleetmcp.URLEnvVar] = true
		stripped[fleetmcp.TokenEnvVar] = true
	}

	// Fold the pass-through into a NAME -> "NAME=VALUE" map (a later duplicate -e for the same NAME
	// wins) plus the first-seen NAME order (to append the ones with no inherited match).
	override := make(map[string]string, len(opts.passthrough))
	var order []string
	for _, kv := range opts.passthrough {
		name := envName(kv)
		if name == "" {
			continue // the CLI already rejects malformed tokens; ignore defensively
		}
		if _, ok := override[name]; !ok {
			order = append(order, name)
		}
		override[name] = kv
	}
	if opts.scope != "" {
		if _, ok := override[sandbox.ScopeEnvVar]; !ok {
			order = append(order, sandbox.ScopeEnvVar)
		}
		override[sandbox.ScopeEnvVar] = opts.scope
	}

	src := os.Environ()
	out := make([]string, 0, len(src)+len(order))
	emitted := make(map[string]bool, len(src))

	// Walk the inherited env in order: drop the stripped names, de-dup per NAME, and replace an
	// overridden NAME with its pass-through value in place.
	for _, kv := range src {
		name := envName(kv)
		if stripped[name] || emitted[name] {
			continue
		}
		emitted[name] = true
		if repl, ok := override[name]; ok {
			out = append(out, repl)
		} else {
			out = append(out, kv)
		}
	}

	// Append pass-through NAMEs that had no inherited match (first-seen order); a stripped name never lands.
	for _, name := range order {
		if stripped[name] || emitted[name] {
			continue
		}
		emitted[name] = true
		out = append(out, override[name])
	}

	return out
}

// envName returns the NAME of a `NAME=VALUE` env entry (the text before the first `=`), or "" when
// there is no `=` or the NAME is empty.
func envName(kv string) string {
	if i := strings.IndexByte(kv, '='); i > 0 {
		return kv[:i]
	}
	return ""
}

// userEnvelope is a stream-json user message as a turn writes it to stdin: the prompt that opens the
// turn, or the worker's nudge.
func userEnvelope(prompt string) ([]byte, error) {
	return marshalEnvelope(map[string]any{
		"type":    "user",
		"message": map[string]any{"role": "user", "content": prompt},
	})
}

// humanEnvelope is a sender's message as a turn under way takes it in: userEnvelope's, marked at its
// top level as its user's own by a field read out of Claude Code's source. It is the envelope the
// message captures were driven with (provenance.json).
func humanEnvelope(prompt string) ([]byte, error) {
	return marshalEnvelope(map[string]any{
		"type":    "user",
		"message": map[string]any{"role": "user", "content": prompt},
		"origin":  map[string]any{"kind": "human"},
	})
}

// marshalEnvelope is one stream-json stdin line.
func marshalEnvelope(env map[string]any) ([]byte, error) {
	b, err := json.Marshal(env)
	if err != nil {
		return nil, err
	}
	return append(b, '\n'), nil
}

// osProcess is the real spawnFunc's process handle. cmd.Wait() must run exactly once and only after
// stdout is fully drained (the StdoutPipe contract), so reap() guards it with waitOnce and every
// caller (the turn's Kill/Wait, the ctx-cancel kill, interrupt) funnels through it.
type osProcess struct {
	cmd   *exec.Cmd
	stdin io.WriteCloser
	lines chan string

	waitOnce sync.Once
	waitErr  error
	done     chan struct{} // closed when the single cmd.Wait() returns
	killOnce sync.Once
}

// osSpawn is the production spawnFunc: it starts `claude` — inside the box when scope is non-nil —
// delivers the envelope on stdin (left open), drains stderr, streams stdout line-by-line, and kills
// the process when ctx is cancelled.
func osSpawn(ctx context.Context, argv []string, cwd string, env []string, scope *sandbox.Scope, prompt string) (process, error) {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = cwd
	cmd.Env = env

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return nil, err
	}
	start := cmd.Start
	if scope != nil {
		start = func() error { return sandbox.Start(cmd, *scope) }
	}
	if err := start(); err != nil {
		return nil, err
	}

	// Drain stderr so a chatty stderr can never fill its pipe buffer and deadlock the stdout reader.
	go func() { _, _ = io.Copy(io.Discard, stderr) }()

	p := &osProcess{cmd: cmd, stdin: stdin, lines: make(chan string, 64), done: make(chan struct{})}
	go streamLines(stdout, p.lines)

	// Kill the process when the turn ctx is cancelled (interrupt / teardown / reap).
	go func() {
		<-ctx.Done()
		p.Kill()
	}()

	envelope, err := userEnvelope(prompt)
	if err == nil {
		err = p.WriteEnvelope(envelope)
	}
	if err != nil {
		p.Kill()
		return nil, err
	}
	return p, nil
}

func (p *osProcess) Lines() <-chan string { return p.lines }
func (p *osProcess) CloseStdin() error    { return p.stdin.Close() }

func (p *osProcess) WriteEnvelope(envelope []byte) error {
	_, err := p.stdin.Write(envelope)
	return err
}

// reap calls cmd.Wait() exactly once and returns its error. Callers MUST have drained stdout to EOF
// first (the StdoutPipe contract) — the turn loop ranges Lines() to close before reaping.
func (p *osProcess) reap() error {
	p.waitOnce.Do(func() {
		p.waitErr = p.cmd.Wait()
		close(p.done)
	})
	<-p.done
	return p.waitErr
}

// Wait reaps the process (blocks until it exits).
func (p *osProcess) Wait() error { return p.reap() }

// Kill sends SIGTERM once, escalating to SIGKILL after killGrace, then reaps. Safe to call from
// several goroutines (terminal teardown, interrupt, ctx-cancel) — the signal escalation runs once
// and the reap is single-flighted.
func (p *osProcess) Kill() {
	proc := p.cmd.Process
	if proc == nil {
		return
	}
	p.killOnce.Do(func() {
		if err := proc.Signal(syscall.SIGTERM); err != nil {
			return // already gone
		}
		go func() {
			select {
			case <-p.done:
			case <-time.After(killGrace):
				_ = proc.Kill()
			}
		}()
	})
	_ = p.reap()
}

// streamLines reads r line by line and sends each stripped line (no trailing newline) to out,
// closing out on EOF. This is the R-047 fix baked into Go: a dedicated reader that LOOPS reading
// every complete buffered line naturally drains a read that pulled the final assistant event AND the
// terminal `result` line together — it never strands the terminal line behind a select/readline gate
// (the claude_session.py hang). bufio.Scanner's buffer is enlarged so long condensed lines never
// overflow.
func streamLines(r io.Reader, out chan<- string) {
	defer close(out)
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 0, 64*1024), 16*1024*1024)
	for scanner.Scan() {
		out <- scanner.Text()
	}
}
