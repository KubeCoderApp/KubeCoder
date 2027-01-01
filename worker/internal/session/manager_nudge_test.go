package session

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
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

// assertNudged checks WHICH nudge the session was relaunched with. It is the only observable the
// restore leaves behind once it has run: the restore consumes both the evidence and the queued
// request, so the persisted row says nothing about either afterwards.
func assertNudged(t *testing.T, l *fakeLauncher, name string, want Nudge) {
	t.Helper()
	if got := lastLaunch(t, l, name).nudge; got != want {
		t.Errorf("launch of %q nudge = %v, want %v", name, got, want)
	}
}

// assertNoWasWorkingClaim asserts the persisted row no longer says its session was working —
// the restore consumed the evidence, and nothing records that a nudge was delivered.
func assertNoWasWorkingClaim(t *testing.T, name string) {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name != name {
			continue
		}
		if s.WasWorking != nil && *s.WasWorking {
			t.Errorf("row %q still claims its session was working after the restore consumed the evidence", name)
		}
		return
	}
	t.Fatalf("no row named %q in the registry", name)
}

// A row that says its session was still working when the pod went down is resumed WITH the nudge,
// and the row the restore persists no longer claims it.
func TestRestoreNudgesWasWorkingSession(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	call := lastLaunch(t, l, "claude")
	if call.sessionID != "sess-1" {
		t.Errorf("restored sessionID = %q, want sess-1 (the nudge rides a resume)", call.sessionID)
	}
	if call.nudge != NudgeInterrupted {
		t.Errorf("launch nudge = %q, want the interrupted nudge for a session that was still working", call.nudge)
	}
	assertNoWasWorkingClaim(t, "claude")
}

// No evidence, and evidence that says the session was NOT working, both resume silently — an absent
// verdict is the same "no nudge" as an explicit false.
func TestRestoreWithoutEvidenceDoesNotNudge(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(false)},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeNone)
	assertNudged(t, l, "claude-2", NudgeNone)
}

// The nudge rides a RESUME. A row carrying the verdict but no session id is restored fresh — there is
// no transcript to carry on from, so it is launched without the nudge.
func TestRestoreWithoutSessionIdDoesNotNudge(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeNone)
}

// A restore that finds the session already alive launches nothing — but it still consumes the
// evidence, so the claim cannot survive to nudge some later boot for an interruption already past.
func TestRestoreClearsEvidenceWhenSessionAlreadyAlive(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.setAlive("claude", true)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if len(l.calls()) != 0 {
		t.Errorf("launches = %+v, want none (the session was already alive)", l.calls())
	}
	assertNoWasWorkingClaim(t, "claude")
}
