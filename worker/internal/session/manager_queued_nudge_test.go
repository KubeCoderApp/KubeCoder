package session

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// assertQueuedNudge checks the PERSISTED row's queued-nudge request: whether it is still standing
// (a boot that has not consumed it yet) or gone (the restore consumed it, or never had one).
func assertQueuedNudge(t *testing.T, name string, want bool) {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name != name {
			continue
		}
		if got := s.NudgeQueued != nil && *s.NudgeQueued; got != want {
			t.Errorf("row %q queued nudge = %v, want %v", name, got, want)
		}
		return
	}
	t.Fatalf("no row named %q in the registry", name)
}

// nextBoot builds a SECOND manager over the SAME registry file — the pod after the one whose restore
// the shutdown cut short. The state dir is a package var this test's first manager already pointed at
// a t.TempDir(), so the new manager reads the very rows the old one left behind; the fresh launcher
// is the new pod's empty tmux server.
func nextBoot(t *testing.T, cfg *config.Config, l *fakeLauncher) *Manager {
	t.Helper()
	holder := NewReportHolder()
	l.holder = holder
	m := NewManager(cfg, l, holder)
	m.dispatchWatch = func(watch func()) { watch() }
	return m
}

// A row that queued a nudge for itself is resumed WITH the queued nudge even though it was not
// working when the pod went down — which is the whole point: the session asked to be woken after a
// restart it expected. The restore consumes the request, so it fires once.
func TestRestoreDeliversTheQueuedNudge(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(false), NudgeQueued: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	call := lastLaunch(t, l, "claude")
	if call.sessionID != "sess-1" {
		t.Errorf("restored sessionID = %q, want sess-1 (the nudge rides a resume)", call.sessionID)
	}
	assertNudged(t, l, "claude", NudgeQueued)
	assertQueuedNudge(t, "claude", false)
}

// A row carrying BOTH the request and the was-working evidence gets the QUEUED wording: the
// session's own rollout is the better account of the restart, and the interrupted wording tells it
// the restart was not caused by its work.
func TestQueuedNudgeOutranksTheWasWorkingEvidence(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true), NudgeQueued: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeQueued)
	assertNoWasWorkingClaim(t, "claude")
	assertQueuedNudge(t, "claude", false)
}

// The queued nudge rides a RESUME like the interrupted one. A row with the request but no session id
// is launched fresh and told nothing — there is no transcript to continue — and the request is
// consumed all the same, so it cannot fire at some later boot.
func TestQueuedNudgeWithoutSessionIdDeliversNothing(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, NudgeQueued: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	assertNudged(t, l, "claude", NudgeNone)
	assertQueuedNudge(t, "claude", false)
}

// A restore that finds the session already alive launches nothing — and still consumes the request,
// exactly as it consumes the was-working evidence on that path.
func TestRestoreClearsTheQueuedNudgeWhenSessionAlreadyAlive(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.setAlive("claude", true)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, NudgeQueued: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if len(l.calls()) != 0 {
		t.Errorf("launches = %+v, want none (the session was already alive)", l.calls())
	}
	assertQueuedNudge(t, "claude", false)
}

// The SIGTERM flip re-verdicts the was-working evidence and must leave the request standing: a
// session that queued a nudge is typically idle by shutdown, so the flip's fresh verdict is exactly
// the wrong answer to write over it.
func TestFlipLeavesTheQueuedNudgeAlone(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning, NudgeQueued: boolPtr(true)},
	}})

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	assertRowStatus(t, "claude", contracts.SessionRegistryStatusWasRunning)
	assertWasWorking(t, "claude", false)
	assertQueuedNudge(t, "claude", true)
}

// The boot capture settles status and the was-working verdict for crash-path rows before the first
// relaunch; the request is neither its input nor its business, so it survives to be consumed by the
// restore that follows.
func TestBootCaptureLeavesTheQueuedNudgeAlone(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning, NudgeQueued: boolPtr(true)},
	}})

	if _, _, err := m.beginRestore(); err != nil {
		t.Fatalf("beginRestore: %v", err)
	}
	assertRowStatus(t, "claude", contracts.SessionRegistryStatusWasRunning)
	assertQueuedNudge(t, "claude", true)
}

// A row the shutdown flip cut the restore short of keeps its request and fires it at the boot after:
// the request has no expiry, so whichever restart comes next is the one that delivers it. The gap
// between two rows is driven by hand, as restoreAll drives it.
func TestQueuedNudgeSurvivesARestoreCutShortByTheFlip(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, NudgeQueued: boolPtr(true)},
	}})

	names, nudges, err := m.beginRestore()
	if err != nil {
		t.Fatalf("beginRestore: %v", err)
	}
	if _, err := m.restoreRow(names[0], nudges[names[0]]); err != nil {
		t.Fatalf("restoreRow %q: %v", names[0], err)
	}
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	carryOn, err := m.restoreRow(names[1], nudges[names[1]])
	if err != nil {
		t.Fatalf("restoreRow %q: %v", names[1], err)
	}
	if carryOn {
		t.Error("the restore carried on past the flip")
	}
	assertQueuedNudge(t, "claude-2", true)

	next := newFakeLauncher()
	if err := nextBoot(t, cfg, next).RestoreAll(); err != nil {
		t.Fatalf("RestoreAll on the next boot: %v", err)
	}
	assertNudged(t, next, "claude-2", NudgeQueued)
	assertQueuedNudge(t, "claude-2", false)
}

// V13 end to end across the two managers: the session queues the request for itself, the write is
// on disk when QueueResumeNudge returns (the assert re-reads the file, not the manager), and the
// pod that comes up next resumes that session with the queued nudge — one it would not otherwise
// have had, the row having gone down not working.
func TestQueueResumeNudgeIsPersistedAndDeliveredByTheNextBoot(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.QueueResumeNudge("claude"); err != nil {
		t.Fatalf("QueueResumeNudge: %v", err)
	}
	assertQueuedNudge(t, "claude", true)

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	next := newFakeLauncher()
	if err := nextBoot(t, cfg, next).RestoreAll(); err != nil {
		t.Fatalf("RestoreAll on the next boot: %v", err)
	}
	assertNudged(t, next, "claude", NudgeQueued)
	assertQueuedNudge(t, "claude", false)
}

// A name the registry does not track is REFUSED with the unknown-session sentinel and appends no
// row: the boot restore only ever resumes sessions the registry already tracks, so a row invented
// here would be a session nothing launched.
func TestQueueResumeNudgeRefusesAnUntrackedName(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.QueueResumeNudge("claude-7"); !IsUnknownSession(err) {
		t.Fatalf("QueueResumeNudge(claude-7) = %v, want the unknown-session sentinel", err)
	}
	rows := ReadRegistry().Sessions
	if len(rows) != 1 || rows[0].Name != "claude" {
		t.Errorf("registry = %+v, want the one seeded row and no row for the untracked name", rows)
	}
	assertQueuedNudge(t, "claude", false)
}
