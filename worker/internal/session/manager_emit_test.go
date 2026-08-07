package session

import (
	"fmt"
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/opensession"
)

// fakeOpenSignaler is an in-package recording open-session hub: it records every Forward and holds a
// scripted subscriber registry — one `declared` entry per connected subscriber, carrying the window
// id that subscriber declared ("" = declared none) — so the manager's routing-aware deliverability
// read is drivable. DeliverableCount applies the REAL opensession.Accepts rather than restating it,
// so a divergence in the predicate cannot hide behind the fake. (It is defined here rather than
// reusing internaltest.FakeOpenSignaler to avoid an import cycle — internaltest imports this
// package.)
type fakeOpenSignaler struct {
	mu       sync.Mutex
	forwards []opensession.Signal
	declared []string
}

func (f *fakeOpenSignaler) Forward(s opensession.Signal) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.forwards = append(f.forwards, s)
}

func (f *fakeOpenSignaler) Subscribe(string) chan opensession.Signal {
	return make(chan opensession.Signal)
}
func (f *fakeOpenSignaler) Unsubscribe(ch chan opensession.Signal) {}
func (f *fakeOpenSignaler) ShutdownC() <-chan struct{}             { return nil }

func (f *fakeOpenSignaler) DeliverableCount(s opensession.Signal) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	n := 0
	for _, windowId := range f.declared {
		if opensession.Accepts(s, windowId) {
			n++
		}
	}
	return n
}

func (f *fakeOpenSignaler) SubscriberCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.declared)
}

func (f *fakeOpenSignaler) snapshot() []opensession.Signal {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]opensession.Signal, len(f.forwards))
	copy(out, f.forwards)
	return out
}

// TS-07-01 (WK-03/Q4): Start emits exactly ONE open-session signal carrying the assigned name + the
// RECORDED entry cwd, and the StartOutcome's deliverable reflects SubscriberCount at emit time.
func TestManagerStartEmitsOneResolvedSignal(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}} // a subscriber is connected -> deliverable
	m.openSignaler = sig

	out, err := m.Start("/work/DesignAssistant", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	forwards := sig.snapshot()
	if len(forwards) != 1 {
		t.Fatalf("forwards = %d, want exactly 1", len(forwards))
	}
	if forwards[0].Name != "claude" {
		t.Errorf("signal name = %q, want claude", forwards[0].Name)
	}
	// The emitted cwd is the RECORDED entry cwd (here /work/DesignAssistant, verbatim) — the same
	// value the registry holds (so a later open-existing carries an identical cwd, WK-02).
	recorded := ReadRegistry().Sessions[0].Cwd
	if forwards[0].Cwd != recorded {
		t.Errorf("signal cwd = %q, want the recorded entry cwd %q", forwards[0].Cwd, recorded)
	}
	if !out.Deliverable {
		t.Errorf("deliverable = false, want true (a subscriber was connected at emit time)")
	}
}

// TS-07-01 (deliverability false): with no subscriber the signal is still emitted but
// deliverable=false.
func TestManagerStartEmitsNotDeliverableNoSubscriber(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{}
	m.openSignaler = sig

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if len(sig.snapshot()) != 1 {
		t.Fatalf("forwards = %d, want 1 (still emitted, just not deliverable)", len(sig.snapshot()))
	}
	if out.Deliverable {
		t.Errorf("deliverable = true, want false (no subscriber connected)")
	}
}

// TS-10-01 (suppress): Start(suppressEmit=true) — the --attach path — emits NO signal and leaves
// deliverable=false.
func TestManagerStartSuppressEmitsNoSignal(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}} // a subscriber IS connected, but suppress must win
	m.openSignaler = sig

	out, err := m.Start("", "", "", true)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (suppressEmit must skip the Forward)", got)
	}
	if out.Deliverable {
		t.Errorf("deliverable = true, want false under suppressEmit")
	}
}

// TS-07-02 (WK-04): Clear emits ZERO signals (it is a relaunch-in-place, not a new session).
func TestManagerClearEmitsNoSignal(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}}
	m.openSignaler = sig
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id"}

	if _, err := m.Clear("claude"); err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (Clear must NOT emit, WK-04)", got)
	}
}

// TS-07-03 (WK-04): RestoreAll emits ZERO signals — both the seeded-empty-registry single-restore
// path and the multi-entry restore path.
func TestManagerRestoreAllEmitsNoSignal(t *testing.T) {
	t.Run("empty registry seeds one without emitting", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{""}}
		m.openSignaler = sig

		if err := m.RestoreAll(); err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
		if got := len(sig.snapshot()); got != 0 {
			t.Errorf("forwards = %d, want 0 (restore must NOT emit, WK-04)", got)
		}
	})

	t.Run("seeded entries restore without emitting", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{""}}
		m.openSignaler = sig
		seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
			{Name: "claude", SessionId: "a", Status: contracts.SessionRegistryStatusWasRunning},
			{Name: "claude-2", SessionId: "b", Status: contracts.SessionRegistryStatusWasRunning},
		}})

		if err := m.RestoreAll(); err != nil {
			t.Fatalf("RestoreAll: %v", err)
		}
		if got := len(sig.snapshot()); got != 0 {
			t.Errorf("forwards = %d, want 0 (restore must NOT emit, WK-04)", got)
		}
	})
}

// TS-07-04 (CT-12): a create whose tmux SPAWN fails emits ZERO signals — the emit is strictly after
// spawn success — and the error propagates (surface-③ 500). This is the create failure mode that
// survives the optimistic rewrite; the emit gate moved from "survived" to "spawned", not away.
func TestManagerStartSpawnFailureEmitsNoSignal(t *testing.T) {
	l := newFakeLauncher()
	l.spawnErr["claude"] = fmt.Errorf("tmux new-session failed")
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}}
	m.openSignaler = sig

	if _, err := m.Start("", "", "", false); err == nil {
		t.Fatalf("expected Start to error when the tmux spawn fails")
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (no emit on spawn failure)", got)
	}
}

// CT-09 (the emit leg, inverting the old "the emit is strictly after launch SURVIVAL" assertion): a
// create whose Claude spawns and then dies inside the settle window STILL emits its one open-session
// signal — the emit happens with survival unknown, so the extension opens the pane immediately. The
// death is then handled by the background watch (it logs + reaps; see the manager test), not by
// withholding the signal.
func TestManagerStartDeathAfterSpawnStillEmits(t *testing.T) {
	l := newFakeLauncher()
	l.dies["claude"] = true // spawns fine, collapses inside the launch-settle window
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}}
	m.openSignaler = sig

	out, err := m.Start("", "", "", false)
	if err != nil {
		t.Fatalf("Start must succeed on a spawned-then-dying Claude: %v", err)
	}
	forwards := sig.snapshot()
	if len(forwards) != 1 || forwards[0].Name != "claude" {
		t.Fatalf("forwards = %+v, want exactly one claude signal (emitted before survival is known)", forwards)
	}
	if !out.Deliverable {
		t.Errorf("deliverable = false, want true (a subscriber was connected at emit time)")
	}
}

// TS-04 backing (manager): OpenExisting emits ONE signal carrying the registry cwd + reports
// deliverability for a known name, and returns the unknown-session sentinel with NO emit for an
// unknown name.
func TestManagerOpenExisting(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{""}}
	m.openSignaler = sig
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude-2", SessionId: "id", Cwd: "/work/other", Status: contracts.SessionRegistryStatusRunning},
	}})

	deliverable, err := m.OpenExisting("claude-2", "", "")
	if err != nil {
		t.Fatalf("OpenExisting: %v", err)
	}
	if !deliverable {
		t.Errorf("deliverable = false, want true (a subscriber was connected)")
	}
	forwards := sig.snapshot()
	if len(forwards) != 1 || forwards[0].Name != "claude-2" || forwards[0].Cwd != "/work/other" {
		t.Fatalf("forwards = %+v, want one {claude-2,/work/other} signal (the registry cwd, WK-14)", forwards)
	}

	// Unknown name: the unknown-session sentinel and NO further emit.
	_, err = m.OpenExisting("nope", "", "")
	if !IsUnknownSession(err) {
		t.Errorf("OpenExisting(unknown) err = %v, want unknown-session sentinel", err)
	}
	if got := len(sig.snapshot()); got != 1 {
		t.Errorf("forwards = %d after unknown-name open, want still 1 (no emit, WK-06)", got)
	}
}
