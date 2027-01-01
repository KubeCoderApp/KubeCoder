package sessioncli

import (
	"fmt"
	"io"
	"os"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// Attach window: when the named session is not yet live (a slow `--resume` mid-flight, or the
// worker's own RestoreAll still bringing it back), poll liveness across this bounded window and
// attach the instant it appears, rather than creating a session (which would race RestoreAll). The
// window is LOCKED at 10s total / 0.25s poll — deliberately more generous than the 3s launch
// settle to cover a slow resume.
const (
	attachWaitSeconds = 10.0
	attachPollSeconds = 0.25
)

// clock abstracts monotonic time + sleep so the attach poll is deterministic in tests (mirrors
// the setup launcher's clock seam; unexported so it adds no second public clock).
type clock interface {
	monotonic() float64
	sleep(seconds float64)
}

type realClock struct{ start time.Time }

func newRealClock() *realClock { return &realClock{start: time.Now()} }

func (c *realClock) monotonic() float64    { return time.Since(c.start).Seconds() }
func (c *realClock) sleep(seconds float64) { time.Sleep(time.Duration(seconds * float64(time.Second))) }

// AttachDeps are the injectable seams the non-interactive `kc session attach <name>` mode depends on.
// Production wires the real liveness check, the terminal test and the tmux-attach exec
// (NewAttachDeps); tests inject a scripted liveness fake, a recording attach seam, and a fakeClock so
// polls never really sleep. There is deliberately NO create/start seam: attach only ever attaches a
// session the liveness check reports alive — it never creates one.
type AttachDeps struct {
	// TmuxAlive reports whether the named tmux session exists (exact-match liveness).
	TmuxAlive func(string) bool
	// IsTTY reports whether a real terminal is attached, gating the exec below as a PRE-check. It has
	// to be one: the production seam is a syscall.Exec that SUCCEEDS, so tmux only discovers the
	// missing terminal once this process image is gone and dies with its own `open terminal failed:
	// not a terminal` — the same reasoning that put the two pre-checks on `kc session` ahead of its
	// routing (Deps.IsTTY, cli.go). Same real-terminal test (term.IsTerminal, not os.ModeCharDevice).
	IsTTY func() bool
	// Attach execs `tmux attach -t =<name>` (replacing the process image in production; tests
	// record the requested name instead).
	Attach func(name string) error
	// NewClock builds a fresh clock per attach (overridable so the poll never sleeps in tests).
	NewClock func() clock
	// Err is the error/usage sink (the mode is a short-lived CLI, it prints to stderr, never slog).
	Err io.Writer
}

// NewAttachDeps wires the production seams: the shared exact-match tmux-liveness check, the CLI's
// one real-terminal test, the tmux-attach exec (replacing the process image), a real monotonic clock,
// and os.Stderr. The decision logic in Attach is what tests cover; the exec + real tmux are exercised
// live (LV-01).
func NewAttachDeps() AttachDeps {
	return AttachDeps{
		TmuxAlive: session.TmuxSessionAlive,
		IsTTY:     isTTY,
		Attach:    attachTmux,
		NewClock:  func() clock { return newRealClock() },
		Err:       os.Stderr,
	}
}

// Attach is the non-interactive `kc session attach <name>` mode the VS Code extension's terminals run.
// It attaches the current process to the exactly-named live tmux session (reusing attachTmux +
// session.TmuxTarget — the single exact-match source), waiting for the session to appear rather
// than creating it. Returns a process exit code:
//
//   - 2 — wrong positional count (zero or 2+): a usage error written to Err.
//   - 3 — the session never appeared within the 10s window.
//   - 1 — any other failure (no terminal to attach in, tmux not on PATH, exec failure).
//
// On success attachTmux replaces the process image (syscall.Exec) and does not return, so the
// production path never reaches `return 0`; tests use a recording Attach seam that returns nil and
// lets Attach fall through to return 0.
func Attach(d AttachDeps, args []string) int {
	if len(args) != 1 {
		fmt.Fprintln(d.Err, "usage: kc session attach <session-name>")
		return 2
	}
	name := args[0]

	// A never-live session maps to exit 3. The liveness seam is a bare func(string) bool, so the
	// can't-happen-in-prod case where tmux is absent from PATH (TmuxSessionAlive returns false on
	// any cmd.Run error) folds into "never appeared" here rather than exit 1 — deliberately not
	// distinguished, since deepening the seam to surface that error buys nothing in the deployed
	// env (tmux is always present; it is how the session being attached exists at all). Exit 1 is
	// reserved for an attach/exec failure on the path below, which is where the brief's "tmux not
	// found / exec failure" case actually fires.
	if !d.TmuxAlive(name) && !waitForSession(d, name) {
		fmt.Fprintf(d.Err, "session %q is not running (it did not come up within %.0fs); run `kc session list` to see the sessions this environment has\n", name, attachWaitSeconds)
		return 3
	}

	// The terminal refusal sits AFTER the liveness verdict, and that placement is what keeps the
	// documented exit map (0 / 2 / 3 / 1) true verbatim: a no-terminal invocation naming a session
	// that is not live still reports the more specific "never appeared" and exits 3, while one naming
	// a live session exits 1 — the code tmux's own post-exec failure carries. Nothing is exec'd
	// either way, so a refusal leaves the session exactly as it found it.
	if !d.IsTTY() {
		fmt.Fprintf(d.Err, "kc session attach needs a terminal to attach in; session %q is live and was left untouched\n", name)
		return 1
	}

	if err := d.Attach(name); err != nil {
		fmt.Fprintln(d.Err, "failed to attach:", err)
		return 1
	}
	return 0
}

// waitForSession polls TmuxAlive across the bounded attach window, returning true the instant the
// session is live. Modelled on the launcher's sessionSurvived poll: a fresh clock, a monotonic
// deadline, sleep between polls (so tests never really sleep), and a trailing re-check. It never
// creates a session.
func waitForSession(d AttachDeps, name string) bool {
	clk := d.NewClock()
	deadline := clk.monotonic() + attachWaitSeconds
	for clk.monotonic() < deadline {
		if d.TmuxAlive(name) {
			return true
		}
		clk.sleep(attachPollSeconds)
	}
	return d.TmuxAlive(name)
}
