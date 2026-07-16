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

func attachDeps(alive func(string) bool, attach func(string) error, errb *bytes.Buffer) AttachDeps {
	return AttachDeps{
		TmuxAlive: alive,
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
	if !strings.Contains(errb.String(), "never appeared") {
		t.Errorf("stderr = %q, want a never-appeared message", errb.String())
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
