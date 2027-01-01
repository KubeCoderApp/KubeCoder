package capability

import (
	"io"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// TS-02-01 (WK-05): Start() fires once for the start→starting transition (the set() the spawn
// success drives). A blocking stdout keeps the settle loop from surfacing a later state, so the only
// set() in the window is the starting one.
func TestTunnelStartFiresStatusSignal(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	tunnel.newClock = func() tunnelClock { return &fakeTunnelClock{} }
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		return &fakeProc{alive: true, stdout: blockingStdout(t)}, nil
	}
	fires := 0
	tunnel.statusSignal = func() { fires++ }

	if st := tunnel.Start(); st.State != contracts.TunnelStateStarting {
		t.Fatalf("state = %q, want starting", st.State)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 for start→starting (WK-05)", fires)
	}
}

// TS-02-01b (WK-05): a spawn FAILURE sets inactive via set() → one fire (state genuinely changed).
func TestTunnelSpawnFailureFiresStatusSignal(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		return nil, io.ErrUnexpectedEOF // any spawn error drives the inactive set()
	}
	fires := 0
	tunnel.statusSignal = func() { fires++ }

	if st := tunnel.Start(); st.State != contracts.TunnelStateInactive {
		t.Fatalf("state = %q, want inactive on spawn failure", st.State)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 for spawn-fail→inactive (WK-05)", fires)
	}
}

// TS-02-02 (WK-05): the asynchronous →login-required transition (parsed from CLI output) fires once.
func TestTunnelLoginRequiredFiresStatusSignal(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	// handleLine is identity-gated (WK-05): set a current proc so the parsed transition applies.
	p := &fakeProc{alive: true}
	tunnel.setProc(p)
	fires := 0
	tunnel.statusSignal = func() { fires++ }

	tunnel.handleLine(p, "To grant access to the server, please log into "+
		"https://github.com/login/device and use code ABCD-1234")
	if st := tunnel.Status(); st.State != contracts.TunnelStateLoginRequired {
		t.Fatalf("state = %q, want login_required", st.State)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 for →login-required (WK-05)", fires)
	}
}

// TS-02-03 (WK-05): the asynchronous →active transition (the tunnel-up banner) fires once.
func TestTunnelActiveFiresStatusSignal(t *testing.T) {
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, WorkRoot: root})
	tunnel := NewCodeTunnel(cfg)
	// handleLine is identity-gated (WK-05): set a current proc so the parsed transition applies.
	p := &fakeProc{alive: true}
	tunnel.setProc(p)
	fires := 0
	tunnel.statusSignal = func() { fires++ }

	tunnel.handleLine(p, activeBanner("ns-proj-abc123"))
	if st := tunnel.Status(); st.State != contracts.TunnelStateActive {
		t.Fatalf("state = %q, want active", st.State)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 for →active (WK-05)", fires)
	}
}

// TS-02-04 (WK-05 process-exit + WK-09): readOutput draining to EOF sets →inactive FROM THE READER
// GOROUTINE, firing at least once. Firing under t.mu from a background goroutine must not deadlock or
// panic — the whole point of WK-09.
func TestTunnelProcessExitFiresStatusSignalFromReaderGoroutine(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	// The reader is identity-gated (WK-05): set this proc as current so its EOF flip applies.
	p := &fakeProc{alive: false}
	tunnel.setProc(p)
	// A non-inactive starting state so the reader's EOF branch performs a real →inactive set().
	tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})

	fired := make(chan struct{}, 4)
	tunnel.statusSignal = func() { fired <- struct{}{} }

	// Drive readOutput ON A BACKGROUND GOROUTINE (as production does): a proc whose stdout is
	// instantly at EOF makes it run its loop once, then set →inactive and fire under t.mu. Firing
	// from a goroutine while holding the lock must not deadlock or panic (WK-09).
	done := make(chan struct{})
	go func() {
		tunnel.readOutput(p)
		close(done)
	}()

	select {
	case <-fired:
	case <-time.After(2 * time.Second):
		t.Fatal("no status fire from the reader goroutine's process-exit→inactive set (WK-05/WK-09)")
	}
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("readOutput did not return after EOF")
	}
	if st := tunnel.Status(); st.State != contracts.TunnelStateInactive {
		t.Fatalf("state = %q, want inactive after process exit", st.State)
	}
}

// TS-02-05 (WK-05): Stop() returns the tunnel to inactive via set() → one fire.
func TestTunnelStopFiresStatusSignal(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	fires := 0
	tunnel.statusSignal = func() { fires++ }

	tunnel.Stop()
	if st := tunnel.Status(); st.State != contracts.TunnelStateInactive {
		t.Fatalf("state = %q, want inactive", st.State)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 for Stop→inactive (WK-05)", fires)
	}
}

// TS-02-06 (WK-08): the fire happens AFTER t.status is set — a signal reading the PRIVATE
// t.status.State (no re-lock; same goroutine, in-package) already observes the new state at fire time.
func TestTunnelStatusSignalFiresAfterStateObservable(t *testing.T) {
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, WorkRoot: root})
	tunnel := NewCodeTunnel(cfg)
	var atFire contracts.TunnelState
	// handleLine is identity-gated (WK-05): set a current proc so the parsed transition applies.
	p := &fakeProc{alive: true}
	tunnel.setProc(p)
	// Read the private field directly (no Status()/re-lock — the mutex is non-reentrant and would
	// deadlock). handleLine runs on this goroutine, so this read is race-free.
	tunnel.statusSignal = func() { atFire = tunnel.status.State }

	tunnel.handleLine(p, activeBanner("ns-proj-abc123"))
	if atFire != contracts.TunnelStateActive {
		t.Errorf("state at fire time = %q, want active already set (WK-08)", atFire)
	}
}
