package envuse

import (
	"sync"
	"testing"
	"time"
)

var t0 = time.Date(2026, 10, 9, 8, 0, 0, 0, time.UTC)

// fakeSSH is a scripted SSH half.
type fakeSSH struct{ open int }

func (f *fakeSSH) OpenSessions() int { return f.open }

// fakeTurns is a scripted session kind.
type fakeTurns struct {
	inFlight bool
	last     time.Time
	asked    int
}

func (f *fakeTurns) TurnInFlight() bool     { f.asked++; return f.inFlight }
func (f *fakeTurns) LastMessage() time.Time { return f.last }

// fakeWindow is a scripted Window half. The grace boundary itself is the viewer presence's, tested
// there; here a window is connected until a test says it lapsed.
type fakeWindow struct {
	last      time.Time
	connected bool
}

func (f *fakeWindow) LastReport() (time.Time, bool) { return f.last, f.connected }

// harness is a monitor over scripted halves, one shared fake clock and a poke counter.
type harness struct {
	m        *Monitor
	window   *fakeWindow
	ssh      *fakeSSH
	headless *fakeTurns
	tmux     *fakeTurns
	clock    time.Time
	mu       sync.Mutex
	pokes    int
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	h := &harness{window: &fakeWindow{}, ssh: &fakeSSH{}, headless: &fakeTurns{}, tmux: &fakeTurns{}, clock: t0}
	h.m = New(h.window, h.ssh, h.headless, h.tmux)
	h.m.now = func() time.Time { return h.clock }
	h.m.SetStatusSignal(func() { h.mu.Lock(); h.pokes++; h.mu.Unlock() })
	return h
}

func (h *harness) advance(d time.Duration) { h.clock = h.clock.Add(d) }

// heartbeat is one viewer report arriving now.
func (h *harness) heartbeat() { h.window.last, h.window.connected = h.clock, true }

// lapse is the window's silence reaching the grace.
func (h *harness) lapse() { h.window.connected = false }

func (h *harness) pokeCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.pokes
}

// expect ticks once and checks the poke count and the served verdict after it.
func (h *harness) expect(t *testing.T, what string, pokes int, inUse bool) {
	t.Helper()
	h.m.tick()
	if got := h.pokeCount(); got != pokes {
		t.Errorf("%s: pokes = %d, want %d", what, got, pokes)
	}
	if got := h.m.Activity().InUse; got != inUse {
		t.Errorf("%s: inUse = %v, want %v", what, got, inUse)
	}
}

// A window's heartbeat holds the environment in use for as long as it keeps arriving, and pokes once
// when the window appears and once when it lapses — never per heartbeat. The window's last report is
// the use it leaves behind.
func TestWindowHeartbeatPokesOnlyOnAppearingAndLapsing(t *testing.T) {
	h := newHarness(t)
	h.expect(t, "no window", 0, false)

	h.heartbeat()
	h.expect(t, "first heartbeat", 1, true)
	for range 20 {
		h.advance(Interval)
		h.heartbeat()
		h.expect(t, "steady heartbeats", 1, true)
	}
	last := h.clock

	h.advance(30 * time.Second)
	h.lapse()
	h.expect(t, "the window lapsed", 2, false)

	a := h.m.Activity()
	if a.LastUsedAt == nil || !a.LastUsedAt.Equal(last) {
		t.Errorf("lastUsedAt = %v, want the last heartbeat %v", a.LastUsedAt, last)
	}
}

// An open SSH session holds the environment in use; its end pokes, and the last tick that saw it open
// is its last use. A tick that also sees a window still keeps that instant current.
func TestSSHSessionHoldsUseAndItsEndIsTheLastUse(t *testing.T) {
	h := newHarness(t)
	h.heartbeat()
	h.ssh.open = 1
	h.expect(t, "window and ssh", 1, true)
	h.advance(Interval)
	h.expect(t, "window still connected, ssh open", 1, true)
	if a := h.m.Activity(); a.LastUsedAt == nil || !a.LastUsedAt.Equal(h.clock) {
		t.Errorf("lastUsedAt under a connected window = %v, want the tick that saw the session %v", a.LastUsedAt, h.clock)
	}

	h.advance(30 * time.Second)
	h.lapse()
	h.expect(t, "window lapsed, ssh open", 1, true)
	h.advance(Interval)
	h.expect(t, "ssh still open", 1, true)
	lastOpen := h.clock

	h.ssh.open = 0
	h.advance(Interval)
	h.expect(t, "ssh closed", 2, false)
	a := h.m.Activity()
	if a.LastUsedAt == nil || !a.LastUsedAt.Equal(lastOpen) {
		t.Errorf("lastUsedAt = %v, want the last tick that saw the session %v", a.LastUsedAt, lastOpen)
	}
}

// An authentication sshd logs pokes when nothing holds the environment in use, so a session that opens
// and closes between two ticks still reaches the controller; under a connected window it pokes
// nothing, because leaving use will. Either way it is the newest use.
func TestLoginPokesOnlyOutOfUse(t *testing.T) {
	h := newHarness(t)
	h.advance(time.Minute)
	h.m.Login()
	if got := h.pokeCount(); got != 1 {
		t.Fatalf("pokes after a login out of use = %d, want 1", got)
	}
	a := h.m.Activity()
	if a.InUse || a.LastUsedAt == nil || !a.LastUsedAt.Equal(h.clock) {
		t.Errorf("activity = %+v, want not in use, last used at the login %v", a, h.clock)
	}
	h.expect(t, "the session ended before the tick", 1, false)

	h.heartbeat()
	h.expect(t, "a window connects", 2, true)
	h.advance(time.Second)
	h.m.Login()
	if got := h.pokeCount(); got != 2 {
		t.Errorf("pokes after a login in use = %d, want 2", got)
	}
}

// A turn in flight in either kind holds the environment in use and pokes on its start and end; the
// interactive half's file reads are skipped while something cheaper already holds it.
func TestTurnInFlightHoldsUse(t *testing.T) {
	h := newHarness(t)
	h.tmux.inFlight = true
	h.expect(t, "interactive turn", 1, true)
	h.tmux.inFlight = false
	h.expect(t, "interactive turn ended", 2, false)

	h.headless.inFlight = true
	h.tmux.asked = 0
	h.expect(t, "headless turn", 3, true)
	if h.tmux.asked != 0 {
		t.Errorf("the interactive half was asked %d times while a headless turn held the environment", h.tmux.asked)
	}
	h.headless.inFlight = false
	h.expect(t, "headless turn ended", 4, false)
}

// lastUsedAt is the newest of every source whether or not the environment is in use now, and absent
// when no source holds an instant.
func TestActivityIsTheNewestSource(t *testing.T) {
	window := &fakeWindow{}
	headless, tmux := &fakeTurns{}, &fakeTurns{}
	m := New(window, &fakeSSH{}, headless, tmux)
	if a := m.Activity(); a.InUse || a.LastUsedAt != nil {
		t.Fatalf("activity with nothing recorded = %+v, want not in use and no lastUsedAt", a)
	}

	tmux.last = t0.Add(3 * time.Minute)
	headless.last = t0.Add(2 * time.Minute)
	window.last = t0.Add(time.Minute)
	a := m.Activity()
	if a.LastUsedAt == nil || !a.LastUsedAt.Equal(tmux.last) {
		t.Errorf("lastUsedAt = %v, want the newest message %v", a.LastUsedAt, tmux.last)
	}

	window.last, window.connected = t0.Add(4*time.Minute), true
	m.tick()
	a = m.Activity()
	if !a.InUse || a.LastUsedAt == nil || !a.LastUsedAt.Equal(window.last) {
		t.Errorf("activity = %+v, want in use, last used at the window's report %v", a, window.last)
	}
}

// Serving /status changes nothing: a read between two ticks neither takes a flip's poke away nor
// adds one.
func TestActivityReadChangesNothing(t *testing.T) {
	h := newHarness(t)
	h.tmux.inFlight = true
	for range 3 {
		h.m.Activity()
	}
	h.expect(t, "the flip after reads", 1, true)
	h.tmux.inFlight = false
	h.m.Activity()
	h.expect(t, "the flip back after a read", 2, false)
}
