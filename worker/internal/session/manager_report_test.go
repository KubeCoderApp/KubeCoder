package session

import (
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// TS-04-01 (ORDERING i): report-after-entry-exists — a session is launched/recorded (the entry
// already exists), then a hook report for that name arrives via ReportStarted. PATH 1b folds the
// authoritative sessionId/cwd/lastActivityAt into the existing entry under the manager mutex.
func TestReportStartedFoldsIntoExistingEntry(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	// Launch records the entry with NO report yet (defined empty id, seeded cwd).
	out, err := m.Start("/work/proj", "", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if out.Result.SessionId != "" {
		t.Fatalf("pre-report sessionId = %q, want empty", out.Result.SessionId)
	}

	// The hook report arrives AFTER the entry exists -> PATH 1b folds it in.
	m.ReportStarted(runtime.SessionReport{
		Name:           "claude",
		SessionId:      "hook-id",
		Cwd:            "/work/proj/sub",
		LastActivityAt: "2026-06-19T13:30:00Z",
	})

	state := ReadRegistry()
	if len(state.Sessions) != 1 {
		t.Fatalf("registry = %+v, want one entry", state.Sessions)
	}
	got := state.Sessions[0]
	if got.SessionId != "hook-id" {
		t.Errorf("sessionId = %q, want hook-id (folded via 1b)", got.SessionId)
	}
	if got.Cwd != "/work/proj/sub" {
		t.Errorf("cwd = %q, want /work/proj/sub (folded via 1b)", got.Cwd)
	}
	wantTs := time.Date(2026, 6, 19, 13, 30, 0, 0, time.UTC)
	if !got.LastActivityAt.Equal(wantTs) {
		t.Errorf("lastActivityAt = %v, want %v (folded via 1b)", got.LastActivityAt, wantTs)
	}
}

// TS-04-01 (no-entry): ReportStarted for a name with NO registry entry stores the report in the
// holder (for the later post-survival fold) and persists nothing — no spurious entry is created.
func TestReportStartedNoEntryHoldsOnly(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "hook-id"})

	if got := ReadRegistry().Sessions; len(got) != 0 {
		t.Errorf("registry = %+v, want empty (a report for an unknown name creates no entry)", got)
	}
	if r, ok := m.holder.Read("claude"); !ok || r.SessionId != "hook-id" {
		t.Errorf("holder = %+v ok=%v, want the report waiting for the later fold", r, ok)
	}
}

// TS-04-03 (ORDERING iii): report-arrives-DURING-a-locked-launch. While Start holds m.mu through the
// tmux spawn and the persist, the report handler goroutine is BLOCKED on m.mu before holder.Put — so
// at the moment PATH 2c runs (still under the lock) the holder is EMPTY and 2c folds nothing. When the
// launch releases the lock, the now-unblocked ReportStarted folds the id into the now-persisted entry
// via PATH 1b. The test asserts the end-state convergence AND that 2c saw an empty holder.
//
// On the optimistic create path this is the NORMAL ordering, not a corner case: the row is persisted
// before the hook can possibly have reported, so 1b is how a created session gets its id.
func TestReportStartedDuringLockedLaunchConvergesVia1b(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	var reportDone sync.WaitGroup
	reportDone.Add(1)
	started := make(chan struct{})
	// At the START of the spawn (the manager holds m.mu here), fire the report goroutine and give it
	// time to block on m.mu before the launch proceeds to the 2c fold.
	l.beforeLaunch["claude"] = func() {
		go func() {
			defer reportDone.Done()
			<-started
			m.ReportStarted(runtime.SessionReport{
				Name:      "claude",
				SessionId: "during-id",
				Cwd:       "/work/during",
			})
		}()
		close(started)
		// Let the goroutine reach (and block on) m.mu. The launch holds the lock throughout, so the
		// report cannot enter ReportStarted / holder.Put until the launch releases it.
		time.Sleep(20 * time.Millisecond)
	}
	// NB: reportOnLaunch is deliberately NOT set for claude, so the only path to "during-id" in the
	// registry is the post-lock PATH 1b — proving 2c saw an empty holder under the lock.

	out, err := m.Start("/work/start", "", "", "", false)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	// At Start's return (the lock just released), 2c folded nothing -> the result still carries the
	// defined empty id (the during-launch report had not yet reached the holder under the lock).
	if out.Result.SessionId != "" {
		t.Fatalf("post-launch result sessionId = %q, want empty (2c saw an empty holder)", out.Result.SessionId)
	}

	// The now-unblocked ReportStarted folds via 1b; wait for it and assert convergence.
	reportDone.Wait()
	state := ReadRegistry()
	if len(state.Sessions) != 1 || state.Sessions[0].SessionId != "during-id" {
		t.Fatalf("registry = %+v, want one entry with during-id (converged via 1b)", state.Sessions)
	}
	if state.Sessions[0].Cwd != "/work/during" {
		t.Errorf("cwd = %q, want /work/during (folded via 1b)", state.Sessions[0].Cwd)
	}
}

// startedRow launches the default session and folds the launched claude's own `startup` report, so
// the row holds "parent-id" — the state a claude started inside that session reports against.
func startedRow(t *testing.T, m *Manager) {
	t.Helper()
	if _, err := m.Start("/work/proj", "", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "parent-id", Cwd: "/work/proj", Source: "startup"})
	if got := ReadRegistry().Sessions; len(got) != 1 || got[0].SessionId != "parent-id" {
		t.Fatalf("registry = %+v, want the launched claude's own startup folded", got)
	}
}

// A claude started inside the session — a `claude -p` from a Bash tool call, a TUI in a tmux of its
// own — inherits $KUBECODER_SESSION_NAME and reports `startup` under the session's name. Its report
// leaves the row and the holder alone (KC-230).
func TestReportStartedIgnoresANestedStartup(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	startedRow(t, m)

	m.ReportStarted(runtime.SessionReport{
		Name:           "claude",
		SessionId:      "nested-id",
		Cwd:            "/work/scratch/probe",
		LastActivityAt: "2026-11-21T10:00:00Z",
		Source:         "startup",
	})

	got := ReadRegistry().Sessions[0]
	if got.SessionId != "parent-id" || got.Cwd != "/work/proj" {
		t.Errorf("row = %+v, want parent-id in /work/proj (the nested start ignored)", got)
	}
	if r, ok := m.holder.Read("claude"); !ok || r.SessionId != "parent-id" {
		t.Errorf("holder = %+v ok=%v, want the parent's report, not the nested one", r, ok)
	}
}

// The session's own `/resume` and `/clear` move it to another conversation inside the process the
// worker launched, so they report `resume` and `clear` with a new id — and must keep re-pointing the
// row. A nested `claude --resume` or a `/clear` in a nested TUI reports the same and re-points it
// too: the source cannot tell the two apart, and that case is out of scope.
func TestReportStartedFoldsResumeAndClearOverAnotherId(t *testing.T) {
	for _, source := range []string{"resume", "clear"} {
		t.Run(source, func(t *testing.T) {
			l := newFakeLauncher()
			m, _, _ := newManager(t, l)
			startedRow(t, m)

			m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "other-id", Cwd: "/work/other", Source: source})

			if got := ReadRegistry().Sessions[0]; got.SessionId != "other-id" || got.Cwd != "/work/other" {
				t.Errorf("row = %+v, want other-id in /work/other (a %s re-points the row)", got, source)
			}
		})
	}
}

// A restore whose resume does not survive runs the fresh fallback: a new conversation whose first
// report is a `startup` with a new id. restoreOne blanks the stale id, so that report folds instead of
// reading as a nested start — and the next restart resumes the fallback's conversation.
func TestRestoreFallbackStartupFolds(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "stale-id", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
	}})
	l.fallsBack["claude"] = true

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	if got := ReadRegistry().Sessions[0].SessionId; got != "" {
		t.Fatalf("restored row sessionId = %q, want blank (the fallback is not the stale conversation)", got)
	}

	m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "fresh-id", Cwd: "/work/p", Source: "startup"})
	if got := ReadRegistry().Sessions[0].SessionId; got != "fresh-id" {
		t.Errorf("row sessionId = %q, want fresh-id (the fallback's own startup folds)", got)
	}
}

// A resume that survives keeps the row's id, so a `startup` under that name afterwards is a nested
// claude's and is ignored, as on a fresh launch.
func TestRestoreResumeKeepsIdAndIgnoresANestedStartup(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Status: contracts.SessionRegistryStatusWasRunning},
	}})

	if err := m.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "sess-1", Cwd: "/work/p", Source: "resume"})
	m.ReportStarted(runtime.SessionReport{Name: "claude", SessionId: "nested-id", Cwd: "/work/scratch", Source: "startup"})

	if got := ReadRegistry().Sessions[0]; got.SessionId != "sess-1" || got.Cwd != "/work/p" {
		t.Errorf("row = %+v, want sess-1 in /work/p (the nested start ignored)", got)
	}
}
