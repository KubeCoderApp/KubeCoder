package session

import (
	"os"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// assertRowStatus checks the PERSISTED row's restore disambiguator.
func assertRowStatus(t *testing.T, name string, want contracts.SessionRegistryStatus) {
	t.Helper()
	for _, s := range ReadRegistry().Sessions {
		if s.Name != name {
			continue
		}
		if s.Status != want {
			t.Errorf("row %q status = %q, want %q", name, s.Status, want)
		}
		return
	}
	t.Fatalf("no row named %q in the registry", name)
}

// The SIGTERM flip is the LAST registry mutation of the pod's lifetime even though it can now land
// between two restored rows (the case #804 records as uncovered: slice 194's per-row locking opened
// the window, and nothing stopped the restore afterwards). Both boot shapes are on the registry —
// a row the previous shutdown left was-running, and a row a crash left running whose evidence says
// it was working — and the first relaunch wipes the status directory, the worst case of a relaunched
// `claude` overwriting the leftovers, so a verdict re-inferred after it would read as not-working.
//
// The gap between two rows is the property under test and the loop offers no other seam to land in
// it deterministically, so the restore is driven row by row exactly as restoreAll drives it — down
// to the carry-on answer, which is what ends that loop.
func TestFlipBetweenRestoredRowsIsTheLastRegistryMutation(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-3","status":"busy"}`)
	// Restoring the first row wipes the directory and the relaunched `claude` writes its own file: from
	// here on, sess-3's evidence exists only in the boot capture.
	l.beforeLaunch["claude"] = func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Errorf("wipe: %v", err)
		}
		writeStatusFile(t, useClaudeHome(t, cfg), "21.json", `{"sessionId":"sess-1","status":"busy"}`)
	}
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
		{Name: "claude-3", SessionId: "sess-3", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
	}})

	names, nudges, err := m.beginRestore()
	if err != nil {
		t.Fatalf("beginRestore: %v", err)
	}
	carryOn, err := m.restoreRow(names[0], nudges[names[0]])
	if err != nil {
		t.Fatalf("restoreRow %q: %v", names[0], err)
	}
	if !carryOn {
		t.Fatal("the restore stopped before the flip had run")
	}

	// SIGTERM lands with two rows still queued.
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	for _, name := range names[1:] {
		carryOn, err := m.restoreRow(name, nudges[name])
		if err != nil {
			t.Fatalf("restoreRow %q: %v", name, err)
		}
		if carryOn {
			t.Fatalf("the restore carried on to %q after the flip; the flip must be the last registry mutation", name)
		}
	}

	// The pod is exiting: the queued rows are not relaunched.
	for _, c := range l.calls() {
		if c.name != "claude" {
			t.Errorf("the restore relaunched %q after the flip had landed", c.name)
		}
	}
	// The registry the pod exits with carries the flip's verdict for the row this boot relaunched
	// (its `claude` is alive, its status file current) and the boot's verdict for the two it never
	// reached — never the running / no-evidence shape a completed restoreOne would leave, and never
	// a verdict re-inferred over the swept directory.
	assertRowStatus(t, "claude", contracts.SessionRegistryStatusWasRunning)
	assertWasWorking(t, "claude", true)
	assertRowStatus(t, "claude-2", contracts.SessionRegistryStatusWasRunning)
	assertWasWorking(t, "claude-2", true)
	assertRowStatus(t, "claude-3", contracts.SessionRegistryStatusWasRunning)
	assertWasWorking(t, "claude-3", true)
}

// The boot capture is DURABLE before the first relaunch, which is what leaves an unreached crash-path
// row holding a verdict at all: it reaches disk as was-running carrying the verdict just inferred for
// it, while a row the previous shutdown already ruled on is left exactly as that flip wrote it. The
// observation is taken from inside the first launch — the moment after which the evidence is gone.
func TestRestorePersistsTheBootCaptureBeforeTheFirstRelaunch(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-2","status":"idle"}`)
	var atFirstLaunch contracts.RuntimeState
	// ReadRegistry() is a package func (no m.mu), so reading it from inside the launch — which runs
	// under m.mu — is safe, the idiom the status-signal tests already use.
	l.beforeLaunch["claude"] = func() { atFirstLaunch = ReadRegistry() }
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-3", SessionId: "sess-3", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}

	want := map[string]bool{"claude": true, "claude-2": false, "claude-3": true}
	for _, s := range atFirstLaunch.Sessions {
		if s.Status != contracts.SessionRegistryStatusWasRunning {
			t.Errorf("row %q status = %q at the first relaunch, want was-running", s.Name, s.Status)
		}
		if s.WasWorking == nil {
			t.Fatalf("row %q carries no verdict at the first relaunch; the boot capture never reached disk", s.Name)
		}
		if *s.WasWorking != want[s.Name] {
			t.Errorf("row %q wasWorking = %v at the first relaunch, want %v", s.Name, *s.WasWorking, want[s.Name])
		}
	}
	if len(atFirstLaunch.Sessions) != 3 {
		t.Errorf("registry at the first relaunch = %+v, want all three rows", atFirstLaunch.Sessions)
	}
}

// The other order: SIGTERM lands before the boot restore ever opens. The restore then does nothing
// at all — no durable capture, no relaunch — so the rows the flip ruled on are what the pod exits
// with. The launch-claude setup step still COMPLETES, so a pod shut down on its way up never emits a
// spurious bring-up error (a failing step would take /readyz down).
func TestFlipBeforeTheRestoreLeavesTheRegistryAlone(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-2","status":"idle"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusRunning},
	}})

	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll must complete the launch-claude step on a pod already shutting down: %v", err)
	}

	if calls := l.calls(); len(calls) != 0 {
		t.Errorf("calls = %+v, want none (the pod is exiting)", calls)
	}
	assertWasWorking(t, "claude", true)
	assertWasWorking(t, "claude-2", false)
	assertRowStatus(t, "claude", contracts.SessionRegistryStatusWasRunning)
	assertRowStatus(t, "claude-2", contracts.SessionRegistryStatusWasRunning)
}

// A flip landing between two rows ends the loop and RestoreAll still returns NIL: the launch-claude
// setup step completes rather than raising, so a pod that is merely exiting emits no spurious
// bring-up error (a failing step takes /readyz down with it). That nil return is also what opens the
// reaper gate, which is safe here because every row the loop abandoned is was-running — the one
// shape reapDead refuses to reap on any path.
//
// The flip cannot be CALLED from a launch: it takes m.mu, which the launching restoreRow holds. What
// lands here instead is the flip's whole effect on the loop — the shutdown mark, written under the
// same lock the flip writes it under and read by the loop's next acquisition, which is the only
// thing the loop consults. The flip's own registry write is driven for real by the between-rows test
// above.
func TestRestoreCutShortByTheFlipCompletesWithoutRaising(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	l.beforeLaunch["claude"] = func() { m.shuttingDown = true }
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
		{Name: "claude-2", SessionId: "sess-2", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
		{Name: "claude-3", SessionId: "sess-3", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning, WasWorking: boolPtr(true)},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("a restore cut short by a landed flip must complete the launch-claude step, not raise: %v", err)
	}

	select {
	case <-m.restoreGate:
	default:
		t.Error("the reaper gate is shut after a shutdown-abandoned restore; the nil return must open it")
	}
	calls := l.calls()
	if len(calls) != 1 || calls[0].name != "claude" {
		t.Errorf("calls = %+v, want the first row only (the pod is exiting)", calls)
	}
	for _, name := range []string{"claude-2", "claude-3"} {
		assertRowStatus(t, name, contracts.SessionRegistryStatusWasRunning)
		assertWasWorking(t, name, true)
	}
}
