package sessioncli

import (
	"bytes"
	"fmt"
	"strings"
	"testing"
)

// fakeAttachClock advances monotonic on each sleep instead of waiting, so the attach poll runs
// deterministically without ever sleeping (the analogue of launch.go's fakeClock).
type fakeAttachClock struct{ now float64 }

func (c *fakeAttachClock) monotonic() float64    { return c.now }
func (c *fakeAttachClock) sleep(seconds float64) { c.now += seconds }

// scriptedAlive returns a TmuxAlive seam that reports false for the first (flipAt-1) calls and
// true from the flipAt-th call onward. flipAt=1 → alive immediately; a huge flipAt → never alive.
// It records how many times it was called so tests can assert no extra liveness probing.
func scriptedAlive(flipAt int, calls *int) func(string) bool {
	return func(string) bool {
		*calls++
		return *calls >= flipAt
	}
}

// recordAttachErr returns an Attach seam that records the requested name and returns err.
func recordAttachErr(attached *[]string, err error) func(string) error {
	return func(name string) error {
		*attached = append(*attached, name)
		return err
	}
}

// attachDeps builds the deps with a terminal present — the ordinary case every pre-terminal-guard
// test below asserts against. The no-terminal tests override IsTTY.
func attachDeps(alive func(string) bool, attach func(string) error, errb *bytes.Buffer) AttachDeps {
	return AttachDeps{
		TmuxAlive: alive,
		IsTTY:     func() bool { return true },
		Attach:    attach,
		NewClock:  func() clock { return &fakeAttachClock{} },
		Err:       errb,
	}
}

// TS-01-01: the session is already live → attach immediately (records the name), no poll, exit 0.
func TestAttachImmediateWhenAlive(t *testing.T) {
	var aliveCalls int
	var attached []string
	var errb bytes.Buffer
	d := attachDeps(scriptedAlive(1, &aliveCalls), recordAttachErr(&attached, nil), &errb)

	if code := Attach(d, []string{"claude"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Fatalf("attached = %v, want [claude]", attached)
	}
	// Already-live → the immediate liveness check passes; the poll is never entered, so liveness is
	// probed exactly once.
	if aliveCalls != 1 {
		t.Errorf("TmuxAlive called %d times, want 1 (no poll on an already-live session)", aliveCalls)
	}
}

// CT-14 (#139): `kc session attach <name>` is the deliberate escape hatch for a SECOND tmux client
// on an already-attached session, and stays so now that the smart default refuses to make one by
// accident. Attach gates on LIVENESS ALONE — AttachDeps carries no AttachedNames seam at all, so
// attachment is structurally incapable of reaching this decision — hence a session with a client
// already attached elsewhere is attached anyway, exit 0, with the name passed through verbatim.
// This test is the regression lock on that: it fails the moment anyone threads an attached-filter
// into the escape hatch, which would close the only deliberate route to a second client.
func TestAttachEscapeHatchAttachesAlreadyAttachedSession(t *testing.T) {
	var aliveCalls int
	var attached []string
	var errb bytes.Buffer
	// The session is live AND (in the #139 scenario) already has a client attached in another
	// terminal. Attach sees only liveness, so it attaches regardless.
	d := attachDeps(scriptedAlive(1, &aliveCalls), recordAttachErr(&attached, nil), &errb)

	if code := Attach(d, []string{"claude"}); code != 0 {
		t.Fatalf("exit = %d, want 0 (attach never consults attachment — a second client is the point)", code)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Fatalf("attached = %v, want [claude] (the escape hatch attaches an already-attached session)", attached)
	}
	if errb.Len() != 0 {
		t.Errorf("stderr = %q, want empty (attaching an already-attached session is not an error)", errb.String())
	}
}

// TS-01-02: the session is absent for the first few polls then becomes live mid-window → attach
// the instant it appears (records the name), with a fakeClock so no real sleep occurs, exit 0.
func TestAttachWaitsThenAttaches(t *testing.T) {
	var aliveCalls int
	var attached []string
	var errb bytes.Buffer
	// Flip alive on the 4th liveness call: call 1 = the immediate pre-poll check (false), calls
	// 2..4 inside the poll, true on the 4th.
	d := attachDeps(scriptedAlive(4, &aliveCalls), recordAttachErr(&attached, nil), &errb)

	if code := Attach(d, []string{"claude"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Fatalf("attached = %v, want [claude] (attached the instant it appeared)", attached)
	}
}

// TS-01-03: the session never appears and the fakeClock advances past the 10s window → no attach,
// exit 3.
func TestAttachNeverAppears(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	// flipAt far beyond the 40 polls the 10s/0.25s window allows → never alive.
	d := attachDeps(scriptedAlive(10000, &aliveCalls), recordAttachErr(&attached, nil), &errb)

	if code := Attach(d, []string{"claude"}); code != 3 {
		t.Fatalf("exit = %d, want 3 (session never appeared)", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none (never attach a session that never appeared)", attached)
	}
	// V09: the refusal names the state the user is in and the command that lists what does exist,
	// never the mechanism that decided it.
	got := errb.String()
	if !strings.Contains(got, `session "claude" is not running`) || !strings.Contains(got, "kc session list") {
		t.Errorf("stderr = %q, want the not-running verdict plus the next step", got)
	}
	if strings.Contains(got, "tmux") {
		t.Errorf("stderr = %q, must not name tmux", got)
	}
}

// TS-01-04: wrong positional count (zero, and separately two) → exit 2 + usage on Err, and neither
// the liveness nor the attach seam is ever touched.
func TestAttachWrongArgCount(t *testing.T) {
	for _, args := range [][]string{{}, {"a", "b"}} {
		aliveCalls := 0
		var attached []string
		var errb bytes.Buffer
		alive := scriptedAlive(1, &aliveCalls)
		d := attachDeps(alive, recordAttachErr(&attached, nil), &errb)

		if code := Attach(d, args); code != 2 {
			t.Fatalf("Attach(%v) exit = %d, want 2 (usage)", args, code)
		}
		if !strings.Contains(errb.String(), "usage:") {
			t.Errorf("Attach(%v) stderr = %q, want a usage message", args, errb.String())
		}
		if aliveCalls != 0 {
			t.Errorf("Attach(%v) probed liveness %d times, want 0 on a usage error", args, aliveCalls)
		}
		if len(attached) != 0 {
			t.Errorf("Attach(%v) attached %v, want none on a usage error", args, attached)
		}
	}
}

// TS-01-05: the session is live but the attach exec fails (tmux not on PATH / exec failure) →
// exit 1 + the error on Err.
func TestAttachExecError(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	d := attachDeps(scriptedAlive(1, &aliveCalls), recordAttachErr(&attached, fmt.Errorf("exec failed")), &errb)

	if code := Attach(d, []string{"claude"}); code != 1 {
		t.Fatalf("exit = %d, want 1 (attach error)", code)
	}
	if len(attached) != 1 || attached[0] != "claude" {
		t.Fatalf("attached = %v, want [claude] (the attach was attempted)", attached)
	}
	if !strings.Contains(errb.String(), "exec failed") {
		t.Errorf("stderr = %q, want the attach error", errb.String())
	}
}

// TS-01-07 (R4): a LIVE session with no terminal → refuse before the exec, exit 1, with a kc-owned
// line on stderr. The load-bearing assertion is that Attach is never INVOKED: the production seam is
// a syscall.Exec that succeeds, so the exit code alone would pass against the unguarded code just as
// it does against the guarded one (the recording fake returns nil) — what changes is that tmux never
// starts and never prints `open terminal failed: not a terminal`.
func TestAttachRefusesWithoutATerminal(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	d := attachDeps(scriptedAlive(1, &aliveCalls), recordAttachErr(&attached, nil), &errb)
	d.IsTTY = func() bool { return false }

	if code := Attach(d, []string{"claude"}); code != 1 {
		t.Fatalf("exit = %d, want 1 (the code tmux's own post-exec failure produced before the guard)", code)
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none: the refusal execs nothing", attached)
	}
	if !strings.Contains(errb.String(), "needs a terminal") {
		t.Errorf("stderr = %q, want a kc-owned line naming the missing terminal", errb.String())
	}
	if strings.Contains(errb.String(), "not a terminal") {
		t.Errorf("stderr = %q, must be kc's own message, not tmux's", errb.String())
	}
}

// TS-01-08 (R4): the terminal guard sits AFTER the liveness verdict, so a no-terminal invocation
// naming a session that never appears keeps reporting the more specific failure and exits 3 — the
// documented exit map (worker/docs/cli-exit-codes.md) does not move for any input.
func TestAttachWithoutATerminalStillReportsNeverAppeared(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	d := attachDeps(scriptedAlive(10000, &aliveCalls), recordAttachErr(&attached, nil), &errb)
	d.IsTTY = func() bool { return false }

	if code := Attach(d, []string{"claude"}); code != 3 {
		t.Fatalf("exit = %d, want 3 (liveness is the more specific verdict and is reached first)", code)
	}
	if !strings.Contains(errb.String(), "is not running") {
		t.Errorf("stderr = %q, want the not-running verdict, not the terminal refusal", errb.String())
	}
	if len(attached) != 0 {
		t.Fatalf("attached = %v, want none", attached)
	}
}

// TS-01-09 (R4): a usage error is still decided before anything else — the terminal is not consulted
// for an invocation that names no session, so `kc session attach` with no args exits 2 either way.
func TestAttachWrongArgCountOutranksTheTerminalGuard(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	ttyCalls := 0
	d := attachDeps(scriptedAlive(1, &aliveCalls), recordAttachErr(&attached, nil), &errb)
	d.IsTTY = func() bool { ttyCalls++; return false }

	if code := Attach(d, nil); code != 2 {
		t.Fatalf("exit = %d, want 2 (usage)", code)
	}
	if ttyCalls != 0 {
		t.Errorf("IsTTY consulted %d times, want 0 on a usage error", ttyCalls)
	}
}

// NewAttachDeps wires every seam Attach dereferences — a nil one is a production panic no unit test
// reaching Attach through a fake could ever see. The terminal test is the CLI's own (isTTY, stdin via
// term.IsTerminal); which answer it gives here depends on how the test binary was started, so only
// the wiring is asserted.
func TestNewAttachDepsWiresEverySeam(t *testing.T) {
	d := NewAttachDeps()
	if d.TmuxAlive == nil || d.IsTTY == nil || d.Attach == nil || d.NewClock == nil || d.Err == nil {
		t.Fatalf("NewAttachDeps left a seam nil: %+v", d)
	}
}

// TS-01-06: across every path the only seams Attach exercises are TmuxAlive + Attach — there is no
// create/start seam wired into AttachDeps, so a session is never created. The compile-time shape of
// AttachDeps (no Start/Create field) plus the per-test assertions above (no attach recorded when a
// session never appears; usage errors touch nothing) together prove it; this test pins that the
// successful waits-then-attaches path records exactly one attach and nothing else.
func TestAttachNeverCreates(t *testing.T) {
	aliveCalls := 0
	var attached []string
	var errb bytes.Buffer
	d := attachDeps(scriptedAlive(3, &aliveCalls), recordAttachErr(&attached, nil), &errb)

	if code := Attach(d, []string{"claude"}); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if len(attached) != 1 {
		t.Fatalf("attached = %v, want exactly one attach (the named session), no create path", attached)
	}
}
