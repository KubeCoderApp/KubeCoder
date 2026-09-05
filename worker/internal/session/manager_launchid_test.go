package session

import "testing"

// V09/V10 (manager half): the launch id reaches the emitted signal on BOTH emit paths — the create
// (Start) and the open-existing (OpenExisting). The picker's two outcomes take one path each, so a
// launch id on only one of them would leave the extension blind to half the sessions its own panel
// lands on.
func TestEmitCarriesLaunchIdOnBothPaths(t *testing.T) {
	t.Run("create", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-a"}}
		m.openSignaler = sig

		if _, err := m.Start("/work/DesignAssistant", "win-a", "launch-1", "", false); err != nil {
			t.Fatalf("Start: %v", err)
		}
		forwards := sig.snapshot()
		if len(forwards) != 1 {
			t.Fatalf("forwards = %d, want exactly 1", len(forwards))
		}
		if forwards[0].LaunchId != "launch-1" || forwards[0].WindowId != "win-a" {
			t.Errorf("signal = %+v, want launchId launch-1 alongside windowId win-a", forwards[0])
		}
	})

	t.Run("open-existing", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-a"}}
		m.openSignaler = sig
		seedOpenTarget(t)

		if _, err := m.OpenExisting("claude-2", "win-a", "launch-1"); err != nil {
			t.Fatalf("OpenExisting: %v", err)
		}
		forwards := sig.snapshot()
		if len(forwards) != 1 {
			t.Fatalf("forwards = %d, want exactly 1", len(forwards))
		}
		if forwards[0].LaunchId != "launch-1" || forwards[0].WindowId != "win-a" {
			t.Errorf("signal = %+v, want launchId launch-1 alongside windowId win-a", forwards[0])
		}
		// The registry cwd still decides where the reconnect opens (WK-14) — the launch id rides
		// alongside, it displaces nothing.
		if forwards[0].Name != "claude-2" || forwards[0].Cwd != "/work/other" {
			t.Errorf("signal = %+v, want {claude-2,/work/other} plus the two ids", forwards[0])
		}
	})
}

// The launch id is inert for ROUTING: deliverability is the window id's read alone (opensession
// .Accepts ignores the launch id), so a launch id neither rescues a signal no live window declared
// nor blocks one that is accepted.
func TestLaunchIdDoesNotAffectDeliverability(t *testing.T) {
	t.Run("a launch id does not rescue an unmatched window id", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-b"}}
		m.openSignaler = sig

		out, err := m.Start("", "win-a", "launch-1", "", false)
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		if out.Deliverable {
			t.Errorf("deliverable = true, want false (the only subscriber declared win-b)")
		}
	})

	t.Run("a launch id does not block a matched window id", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		sig := &fakeOpenSignaler{declared: []string{"win-a"}}
		m.openSignaler = sig

		out, err := m.Start("", "win-a", "launch-1", "", false)
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		if !out.Deliverable {
			t.Errorf("deliverable = false, want true (the subscriber declared win-a)")
		}
	})
}

// suppressEmit still wins over a launch id: the daemon obeys what it is told to do, and it is `kc`
// that decides an --attach create with a launch id should emit (sessioncli.startInCwd).
func TestSuppressEmitWinsOverLaunchId(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	sig := &fakeOpenSignaler{declared: []string{"win-a"}}
	m.openSignaler = sig

	if _, err := m.Start("", "win-a", "launch-1", "", true); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := len(sig.snapshot()); got != 0 {
		t.Errorf("forwards = %d, want 0 (suppressEmit skips the Forward whatever ids the request carried)", got)
	}
}
