package session

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// seedOpenTarget seeds one running registry row the open-existing path can find.
func seedOpenTarget(t *testing.T) {
	t.Helper()
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude-2", SessionId: "id", Cwd: "/work/other", Status: contracts.SessionRegistryStatusRunning},
	}})
}

// CT-03 (manager half): the window id reaches the emitted signal on BOTH emit paths — the create
// (Start) and the open-existing (OpenExisting) — and the two produce an IDENTICAL signal shape. The
// extension cannot tell the emitters apart, so a window id on only one of them would leave the panel
// fanning out to every window on the other.
func TestEmitCarriesWindowIdOnBothPaths(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-a"}}
		m.openSignaler = sig

		if _, err := m.Start("/work/DesignAssistant", "win-a", "", "", false); err != nil {
			t.Fatalf("Start: %v", err)
		}
		forwards := sig.snapshot()
		if len(forwards) != 1 {
			t.Fatalf("forwards = %d, want exactly 1", len(forwards))
		}
		if forwards[0].WindowId != "win-a" {
			t.Errorf("signal windowId = %q, want win-a", forwards[0].WindowId)
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-a"}}
		m.openSignaler = sig
		seedOpenTarget(t)

		if _, err := m.OpenExisting("claude-2", "win-a", ""); err != nil {
			t.Fatalf("OpenExisting: %v", err)
		}
		forwards := sig.snapshot()
		if len(forwards) != 1 {
			t.Fatalf("forwards = %d, want exactly 1", len(forwards))
		}
		if forwards[0].WindowId != "win-a" {
			t.Errorf("signal windowId = %q, want win-a", forwards[0].WindowId)
		}
		// The cwd still comes from the REGISTRY (WK-14) — the window id rides alongside it, it does not
		// displace anything.
		if forwards[0].Name != "claude-2" || forwards[0].Cwd != "/work/other" {
			t.Errorf("signal = %+v, want {claude-2,/work/other} plus the window id", forwards[0])
		}
	})
}

// An EMPTY window id travels cleanly on both paths: the signal carries no window, which every
// subscriber accepts (the bot / plain-pod-shell behaviour, unchanged).
func TestEmitWithoutWindowIdStaysUnscoped(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b"}}
		m.openSignaler = sig

		out, err := m.Start("", "", "", "", false)
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		if got := sig.snapshot()[0].WindowId; got != "" {
			t.Errorf("signal windowId = %q, want empty", got)
		}
		if !out.Deliverable {
			t.Errorf("deliverable = false, want true (an unscoped signal is accepted by every subscriber)")
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b"}}
		m.openSignaler = sig
		seedOpenTarget(t)

		deliverable, err := m.OpenExisting("claude-2", "", "")
		if err != nil {
			t.Fatalf("OpenExisting: %v", err)
		}
		if got := sig.snapshot()[0].WindowId; got != "" {
			t.Errorf("signal windowId = %q, want empty", got)
		}
		if !deliverable {
			t.Errorf("deliverable = false, want true (an unscoped signal is accepted by every subscriber)")
		}
	})
}

// CT-27 (manager half): deliverability is routing-aware. A window id no connected subscriber
// declared reports NOT deliverable — even though a subscriber IS connected — on both emit paths. The
// signal is still forwarded; only what `kc` is told changes.
func TestDeliverabilityIsRoutingAware(t *testing.T) {
	t.Run("create with a differing window id", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b"}} // connected, but speaks for another window
		m.openSignaler = sig

		out, err := m.Start("", "win-a", "", "", false)
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		if out.Deliverable {
			t.Errorf("deliverable = true, want false (the only subscriber declared win-b, the signal names win-a)")
		}
		if len(sig.snapshot()) != 1 {
			t.Errorf("forwards = %d, want 1 (still emitted — only the COUNT is routing-aware)", len(sig.snapshot()))
		}
		if sig.SubscriberCount() != 1 {
			t.Errorf("SubscriberCount = %d, want 1 — a subscriber IS connected; that is the point", sig.SubscriberCount())
		}
	})

	t.Run("open-existing with a differing window id", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b"}}
		m.openSignaler = sig
		seedOpenTarget(t)

		deliverable, err := m.OpenExisting("claude-2", "win-a", "")
		if err != nil {
			t.Fatalf("OpenExisting: %v", err)
		}
		if deliverable {
			t.Errorf("deliverable = true, want false (no connected subscriber accepts win-a)")
		}
		if len(sig.snapshot()) != 1 {
			t.Errorf("forwards = %d, want 1 (still emitted)", len(sig.snapshot()))
		}
	})

	t.Run("create with a MATCHING window id is deliverable", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b", "win-a"}}
		m.openSignaler = sig

		out, err := m.Start("", "win-a", "", "", false)
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		if !out.Deliverable {
			t.Errorf("deliverable = false, want true (one of the two subscribers declared win-a)")
		}
	})
}

// CT-26 (manager half): the unknown-name 404 path is untouched by the window id — the sentinel comes
// back and NOTHING is emitted, with or without one.
func TestOpenExistingUnknownNameEmitsNothingWithWindowId(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{"win-a"}}
	m.openSignaler = sig

	if _, err := m.OpenExisting("nope", "win-a", ""); !IsUnknownSession(err) {
		t.Errorf("OpenExisting(unknown, win-a) err = %v, want the unknown-session sentinel", err)
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (an unknown name emits nothing, WK-06)", got)
	}
}

// CT-26 (the create attach arm): suppressEmit still wins over a window id — the --attach create emits
// nothing at all, so there is no signal for a window to open and no double-open.
func TestSuppressEmitWinsOverWindowId(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{"win-a"}}
	m.openSignaler = sig

	out, err := m.Start("", "win-a", "", "", true)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (suppressEmit must skip the Forward whatever the window id)", got)
	}
	if out.Deliverable {
		t.Errorf("deliverable = true, want false under suppressEmit")
	}
}
