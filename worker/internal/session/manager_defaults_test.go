package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
)

// NewManager's field-injected production defaults are WIRING, and wiring no test drives is wiring a
// later edit can drop unnoticed: this package's factories override kill and now, and the two signal
// seams are overridden by the individual tests that watch them (manager_emit_test.go,
// manager_status_signal_test.go), so with no test holding them at their defaults, replacing
// `kill: killTmuxSession` with a no-op left the whole worker suite green (card #684). Each test below drives ONE seam
// through a Manager built by NewManager with nothing overridden but dispatchWatch — the create
// path's survival watch, which runs synchronously here so no goroutine outlives the test, and which
// is itself pinned by TestStartProductionDispatchIsAsync.
//
// The fifth default, titler, is pinned by TestNewManagerWiresTranscriptTitler (manager_local_test.go)
// in the same form; it is not restated here.

// newManagerAllDefaults wires a Manager over a t.TempDir() state dir exactly as NewManager builds
// it — kill, now, titler, statusSignal and openSignaler all left at their production defaults. Its
// cfg follows newManagerProdDispatch's (a TempDir WorkRoot, cwd "proj") and adds a TempDir Home, so
// the create path resolves without reading anything real.
func newManagerAllDefaults(t *testing.T, l *fakeLauncher) *Manager {
	t.Helper()
	useStateDir(t, t.TempDir())
	cfg := &config.Config{WorkRoot: t.TempDir(), Home: t.TempDir()}
	cfg.Env.Cwd = "proj"
	holder := NewReportHolder()
	l.holder = holder
	m := NewManager(cfg, l, holder)
	m.dispatchWatch = func(watch func()) { watch() }
	return m
}

// kill: Stop on a manager holding the default must reach REAL tmux and take the session down —
// the witnessed case. A no-op default leaves claude standing on the server and fails here. The
// second session is what keeps the server up past the kill (tmux exits with its last session), so
// the surviving set is read from tmux itself rather than from the seam under test. What
// killTmuxSession itself guarantees — the liveness guard, the exact match, the absent-target no-op
// — is pinned against real tmux in session_test.go (TS-01-03/04/05/09) and is not restated.
func TestNewManagerWiresRealTmuxKill(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude")
	srv.NewSession("claude-2")

	m := newManagerAllDefaults(t, newFakeLauncher())
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.Stop("claude"); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Errorf("sessions after Stop(claude) = %v, want [claude-2] — the Manager's default kill must be killTmuxSession, not an inert seam", got)
	}
}

// now: the lastActivityAt a fresh row is seeded with must come off the real wall clock, so it lands
// inside the bracket this test takes around the create. Every other factory pins now to a fixed
// instant — a default wired to the zero instant, or to any fixture, falls outside.
func TestNewManagerWiresWallClockNow(t *testing.T) {
	m := newManagerAllDefaults(t, newFakeLauncher())

	before := time.Now().UTC()
	if _, err := m.Start("", "", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	after := time.Now().UTC()

	rows := ReadRegistry().Sessions
	if len(rows) != 1 {
		t.Fatalf("registry = %+v, want the one created row", rows)
	}
	if ts := rows[0].LastActivityAt; ts.Before(before) || ts.After(after) {
		t.Errorf("seeded lastActivityAt = %s, want an instant inside [%s, %s] — NewManager must wire now to time.Now", ts, before, after)
	}
}

// openSignaler: NewManager leaves it at the inert noopSignaler so the manager is usable BEFORE
// main.go calls SetOpenSignaler — the boot RestoreAll runs in exactly that window. Dropping the
// default leaves a nil interface whose first emit panics; wiring anything that reports subscribers
// would make a create claim a deliverability no extension asked for.
func TestNewManagerWiresNoopOpenSignaler(t *testing.T) {
	m := newManagerAllDefaults(t, newFakeLauncher())
	if _, ok := m.openSignaler.(noopSignaler); !ok {
		t.Fatalf("NewManager openSignaler = %T, want noopSignaler", m.openSignaler)
	}

	out, err := m.Start("", "win-1", "launch-1", "", false) // emits through the default
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if out.Deliverable {
		t.Error("create through the default signaler reported deliverable = true, want false — no subscriber can exist before SetOpenSignaler")
	}
}

// statusSignal: NewManager leaves it at the inert no-op so the sole registry writer has a callable
// poke BEFORE main.go calls SetStatusSignal — write() fires it unconditionally on every successful
// persist, so dropping the default panics on the boot restore's own first write.
func TestNewManagerWiresInertStatusSignal(t *testing.T) {
	m := newManagerAllDefaults(t, newFakeLauncher())
	if m.statusSignal == nil {
		t.Fatal("NewManager left statusSignal nil; every registry write pokes through it")
	}

	if _, err := m.Start("", "", "", "", false); err != nil { // persists through the default poke
		t.Fatalf("Start: %v", err)
	}
	if got := ReadRegistry().Sessions; len(got) != 1 {
		t.Errorf("registry = %+v, want the created row persisted through the default poke", got)
	}
}
