package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// The boot restore holds the manager mutex for ONE ROW at a time, so a /status pull landing
// mid-restore is answered while the rest of the fleet is still queued rather than parked behind the
// whole loop (which at roughly six rows outlasts the controller's 15 s worker read timeout). The
// rows it has not reached yet answer `stopped` from tmux liveness — the accepted, self-correcting
// cost of a non-atomic restore.
func TestListAnswersWhileTheRestoreIsStillRunning(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	// Every launch announces itself and then parks until the test releases that row, so the restore
	// advances one row per release and no wall clock is involved in reaching a given point.
	names := []string{"claude", "claude-2", "claude-3", "claude-4"}
	entered := map[string]chan struct{}{}
	gate := map[string]chan struct{}{}
	rows := make([]contracts.SessionEntry, 0, len(names))
	for _, name := range names {
		enteredCh, gateCh := make(chan struct{}), make(chan struct{})
		entered[name], gate[name] = enteredCh, gateCh
		l.beforeLaunch[name] = func() {
			close(enteredCh)
			<-gateCh
		}
		rows = append(rows, contracts.SessionEntry{
			Name: name, SessionId: "sess-" + name, Cwd: "/work/p",
			Status: contracts.SessionRegistryStatusWasRunning,
		})
	}
	seedRegistry(t, contracts.RuntimeState{Sessions: rows})

	restored := make(chan error, 1)
	go func() { restored <- m.RestoreAll() }()

	// The list lands while the FIRST row's launch is in flight — the one restoreOne it may have to
	// wait for.
	<-entered[names[0]]
	listed := make(chan contracts.SessionListResponse, 1)
	go func() { listed <- m.List() }()

	var views contracts.SessionListResponse
	answeredAfter := -1
	for i, name := range names {
		close(gate[name])
		select {
		case views = <-listed:
			answeredAfter = i
		case <-time.After(500 * time.Millisecond):
		}
		if answeredAfter >= 0 {
			for _, rest := range names[i+1:] {
				close(gate[rest])
			}
			break
		}
	}
	if err := <-restored; err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if answeredAfter < 0 {
		views = <-listed
	}
	if answeredAfter < 0 || answeredAfter == len(names)-1 {
		t.Fatalf("the session list answered only once the whole restore had finished; it must wait for no more than the row in flight")
	}

	states := map[string]contracts.SessionState{}
	for _, v := range views.Sessions {
		states[v.Name] = v.State
	}
	if got := states[names[0]]; got != contracts.SessionStateRunning {
		t.Errorf("restored row %q = %q, want running", names[0], got)
	}
	last := names[len(names)-1]
	if got := states[last]; got != contracts.SessionStateStopped {
		t.Errorf("not-yet-restored row %q = %q, want stopped (derived from tmux liveness, never blocked on the restore)", last, got)
	}
}

// Each row is restored under its own lock over a FRESHLY read registry, so an operation that landed
// in the gap between two rows survives whole: a session started mid-boot is not clobbered by a
// snapshot read before it existed, and a session stopped mid-boot is skipped rather than relaunched
// from that snapshot. Driven row by row exactly as restoreAll drives it — the gap between rows is
// the property under test, and the loop offers no other seam to land in it deterministically.
func TestRestoreRereadsTheRegistryForEveryRow(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	names, nudges, err := m.beginRestore()
	if err != nil {
		t.Fatalf("beginRestore: %v", err)
	}
	if _, err := m.restoreRow(names[0], nudges[names[0]]); err != nil {
		t.Fatalf("restoreRow %q: %v", names[0], err)
	}

	// The gap: an operator starts one session and stops another while the restore is between rows.
	if _, err := m.Start("", "", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if err := m.Stop("claude-2"); err != nil {
		t.Fatalf("Stop: %v", err)
	}

	for _, name := range names[1:] {
		if _, err := m.restoreRow(name, nudges[name]); err != nil {
			t.Fatalf("restoreRow %q: %v", name, err)
		}
	}

	got := map[string]contracts.SessionRegistryStatus{}
	for _, s := range ReadRegistry().Sessions {
		got[s.Name] = s.Status
	}
	if _, ok := got["claude-3"]; !ok {
		t.Errorf("registry = %v, want the mid-boot start to survive the rows restored after it", got)
	}
	if _, ok := got["claude-2"]; ok {
		t.Errorf("registry = %v, want the mid-boot stop to stand — a stale snapshot brought the row back", got)
	}
	for _, c := range l.calls() {
		if c.name == "claude-2" {
			t.Errorf("the restore relaunched %q after a mid-boot stop removed it", c.name)
		}
	}
}
