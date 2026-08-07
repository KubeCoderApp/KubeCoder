package session

import (
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// lastLaunch returns the launcher's most recent launch of the named session — what the restore
// actually asked for, the nudge decision included.
func lastLaunch(t *testing.T, l *fakeLauncher, name string) launchCall {
	t.Helper()
	calls := l.calls()
	for i := len(calls) - 1; i >= 0; i-- {
		if calls[i].name == name {
			return calls[i]
		}
	}
	t.Fatalf("no launch recorded for %q", name)
	return launchCall{}
}

// assertNudged checks whether the session was relaunched WITH the restore nudge. It is the only
// observable the boot capture leaves behind once the restore has run: the restore consumes the
// evidence, so the persisted row says nothing about it afterwards.
func assertNudged(t *testing.T, l *fakeLauncher, name string, want bool) {
	t.Helper()
	if got := lastLaunch(t, l, name).nudge; got != want {
		t.Errorf("launch of %q nudge = %v, want %v", name, got, want)
	}
}

// assertNoInterruptedClaim asserts the persisted row no longer says its session was interrupted —
// the restore consumed the evidence, and nothing records that a nudge was delivered.
func assertNoInterruptedClaim(t *testing.T, name string) {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name != name {
			continue
		}
		if s.Interrupted != nil && *s.Interrupted {
			t.Errorf("row %q still claims its session was interrupted after the restore consumed the evidence", name)
		}
		return
	}
	t.Fatalf("no row named %q in the registry", name)
}

// A row that says its session was still working when the pod went down is resumed WITH the nudge,
// and the row the restore persists no longer claims it.
func TestRestoreNudgesInterruptedSession(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, Interrupted: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	call := lastLaunch(t, l, "claude")
	if call.sessionID != "sess-1" {
		t.Errorf("restored sessionID = %q, want sess-1 (the nudge rides a resume)", call.sessionID)
	}
	if !call.nudge {
		t.Errorf("an interrupted session must be resumed with the nudge")
	}
	assertNoInterruptedClaim(t, "claude")
}

// No evidence, and evidence that says the session was NOT working, both resume silently — an absent
// verdict is the same "no nudge" as an explicit false.
func TestRestoreWithoutEvidenceDoesNotNudge(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, Interrupted: boolPtr(false)},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", false)
	assertNudged(t, l, "claude-2", false)
}

// The nudge rides a RESUME. A row carrying the verdict but no session id is restored fresh — there is
// no transcript to carry on from, so it is launched without the nudge.
func TestRestoreWithoutSessionIdDoesNotNudge(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, Interrupted: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", false)
}

// A restore that finds the session already alive launches nothing — but it still consumes the
// evidence, so the claim cannot survive to nudge some later boot for an interruption already past.
func TestRestoreClearsEvidenceWhenSessionAlreadyAlive(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.setAlive("claude", true)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, Interrupted: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if len(l.calls()) != 0 {
		t.Errorf("launches = %+v, want none (the session was already alive)", l.calls())
	}
	assertNoInterruptedClaim(t, "claude")
}

// Clear is a deliberate operator action that relaunches FRESH in the slot: it never nudges, whatever
// the cleared row claimed.
func TestClearNeverNudges(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.setAlive("claude", true)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning, Interrupted: boolPtr(true)},
	}})

	if _, err := m.Clear("claude"); err != nil {
		t.Fatalf("Clear: %v", err)
	}
	call := lastLaunch(t, l, "claude")
	if call.sessionID != "" {
		t.Errorf("Clear relaunched with sessionID %q, want a fresh launch", call.sessionID)
	}
	if call.nudge {
		t.Errorf("Clear must never nudge")
	}
}
