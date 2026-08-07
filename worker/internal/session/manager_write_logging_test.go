package session

import (
	"context"
	"log/slog"
	"os"
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// writeFailureMsg is the ONE message the sole registry writer (Manager.write) emits for a failed
// persist. Every test below asserts against it — no caller may log a write failure of its own (#198).
const writeFailureMsg = "failed to persist session registry"

// recordingHandler captures the slog Records the manager emits through the default logger, so the
// tests assert on real log lines instead of scraping stderr. Mutex-guarded: the reaper path logs from
// whichever goroutine ticks the monitor, so the suite stays clean under -race.
type recordingHandler struct {
	mu      sync.Mutex
	records []slog.Record
}

func (h *recordingHandler) Enabled(context.Context, slog.Level) bool { return true }

func (h *recordingHandler) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.records = append(h.records, r.Clone())
	return nil
}

func (h *recordingHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *recordingHandler) WithGroup(string) slog.Handler      { return h }

// errors returns every ERROR-level record captured, whatever its message. The "exactly once"
// assertions count ALL error lines (not just the writer's), so a caller that starts double-logging a
// write failure fails the test.
func (h *recordingHandler) errors() []slog.Record {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]slog.Record, 0, len(h.records))
	for _, r := range h.records {
		if r.Level == slog.LevelError {
			out = append(out, r)
		}
	}
	return out
}

// captureLogs installs a recording handler as the default logger for the duration of the test (the
// manager logs through the package-level slog functions), restoring the prior default on cleanup.
func captureLogs(t *testing.T) *recordingHandler {
	t.Helper()
	h := &recordingHandler{}
	prev := slog.Default()
	slog.SetDefault(slog.New(h))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return h
}

// breakRegistryWrites makes every subsequent WriteRegistry fail while ReadRegistry keeps working: the
// atomic write's temp path is occupied by a DIRECTORY, so its os.WriteFile fails (EISDIR) and the
// rename is never reached. It stands in for the prd EACCES on a root-owned state dir (#197) but is
// deterministic and uid-independent (a chmod-based denial is a no-op for a root test runner), and it
// leaves the registry FILE readable — which is what the Stop / Clear / reap / restore paths need to
// find their entry before they write.
func breakRegistryWrites(t *testing.T) {
	t.Helper()
	if err := os.MkdirAll(RegistryPath()+".tmp", 0o755); err != nil {
		t.Fatalf("breakRegistryWrites: %v", err)
	}
}

// assertOneWriteFailureLogged asserts the failed persist produced EXACTLY ONE error line in total
// (CT-07: never silent, never doubled) and that it is the writer's line carrying the registry PATH,
// the error, and the caller's op/name context (CT-06).
func assertOneWriteFailureLogged(t *testing.T, h *recordingHandler, wantOp, wantName string) {
	t.Helper()
	errs := h.errors()
	if len(errs) != 1 {
		t.Fatalf("error log lines = %d %v, want exactly 1 (the sole writer's)", len(errs), messages(errs))
	}
	r := errs[0]
	if r.Message != writeFailureMsg {
		t.Fatalf("error message = %q, want %q", r.Message, writeFailureMsg)
	}
	a := recordAttrs(r)
	if a["path"] != RegistryPath() {
		t.Errorf("path attr = %q, want the registry path %q", a["path"], RegistryPath())
	}
	if a["error"] == "" {
		t.Errorf("error attr is empty; want the underlying write error")
	}
	if a["op"] != wantOp {
		t.Errorf("op attr = %q, want %q", a["op"], wantOp)
	}
	if wantName != "" && a["name"] != wantName {
		t.Errorf("name attr = %q, want %q", a["name"], wantName)
	}
}

// recordAttrs flattens a record's attributes into key -> rendered value.
func recordAttrs(r slog.Record) map[string]string {
	out := make(map[string]string, r.NumAttrs())
	r.Attrs(func(a slog.Attr) bool {
		out[a.Key] = a.Value.String()
		return true
	})
	return out
}

// messages renders the captured error messages for a failure report.
func messages(records []slog.Record) []string {
	out := make([]string, 0, len(records))
	for _, r := range records {
		out = append(out, r.Message)
	}
	return out
}

// TS-02-01 (CT-06/CT-07/CT-08): a create whose registry write fails logs ONE error with the path +
// the error, still returns the error to the caller (the handler's 500), persists nothing, and does NOT
// fire the status-changed signal (WK-08 — logging must not move the poke off the success path).
func TestStartRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	fires := 0
	m.statusSignal = func() { fires++ }
	h := captureLogs(t)
	breakRegistryWrites(t)

	if _, err := m.Start("", "", "", false); err == nil {
		t.Fatal("Start must still return the registry-write error (behaviour unchanged)")
	}
	assertOneWriteFailureLogged(t, h, "launch", "claude")
	if fires != 0 {
		t.Errorf("status fires = %d, want 0 (a failed persist never signals state that did not land)", fires)
	}
	if len(ReadRegistry().Sessions) != 0 {
		t.Errorf("registry = %+v, want no persisted entry", ReadRegistry().Sessions)
	}
}

// TS-02-02: Clear's relaunch persists through the same launchAndRecord funnel — a failed write there
// is logged once and still returned (500).
func TestClearRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	h := captureLogs(t)
	breakRegistryWrites(t)

	if _, err := m.Clear("claude"); err == nil {
		t.Fatal("Clear must still return the registry-write error")
	}
	assertOneWriteFailureLogged(t, h, "launch", "claude")
}

// TS-02-03: Stop's entry removal was silent before — a failed write now logs once and is still
// returned.
func TestStopRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	h := captureLogs(t)
	breakRegistryWrites(t)

	if err := m.Stop("claude"); err == nil {
		t.Fatal("Stop must still return the registry-write error")
	}
	assertOneWriteFailureLogged(t, h, "stop", "claude")
}

// TS-02-04: restore (the launch-claude setup step) persists through upsert — a failed write there was
// silent; it now logs once and still fails the step (→ /readyz not ready).
func TestRestoreRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if err := WriteRegistry(contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "prior-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusWasRunning},
	}}); err != nil {
		t.Fatalf("seed registry: %v", err)
	}
	h := captureLogs(t)
	breakRegistryWrites(t)

	if err := m.RestoreAll(); err == nil {
		t.Fatal("RestoreAll must still fail the setup step on a registry-write error")
	}
	assertOneWriteFailureLogged(t, h, "restore", "claude")
}

// TS-02-05: the reaper's write failure is logged too. reapDead returns its error BARE and its caller
// (monitorTick) no longer logs — this is the direct proof that centralizing the log in Manager.write
// covers a caller that does not log for itself (and any future caller of reapDead).
func TestReapDeadRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	l.setAlive("claude", false) // the session ended in tmux -> the next tick reaps it
	h := captureLogs(t)
	breakRegistryWrites(t)

	m.monitorTick()

	assertOneWriteFailureLogged(t, h, "reap", "claude")
	// The reap did not land, so the entry survives — the monitor retries on its next tick.
	if len(ReadRegistry().Sessions) != 1 {
		t.Errorf("registry = %+v, want the un-reaped entry to survive the failed write", ReadRegistry().Sessions)
	}
}

// TS-02-06: the late hook-report fold logged in place before; it must now log EXACTLY once (the
// writer's line), not twice.
func TestReportStartedRegistryWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	h := captureLogs(t)
	breakRegistryWrites(t)

	m.ReportStarted(runtime.SessionReport{
		Name:           "claude",
		SessionId:      "hook-id",
		Cwd:            "/work/proj",
		Source:         "startup",
		LastActivityAt: "2026-06-19T13:30:00Z",
	})

	assertOneWriteFailureLogged(t, h, "fold-report", "claude")
}

// TS-02-07: the SIGTERM flip logged caller-side (main.go) before; it must now log EXACTLY once and
// still return the error so shutdown continues best-effort.
func TestFlipRunningToWasRunningWriteFailureLoggedOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	h := captureLogs(t)
	breakRegistryWrites(t)

	if err := m.FlipRunningToWasRunning(); err == nil {
		t.Fatal("FlipRunningToWasRunning must still return the registry-write error")
	}
	assertOneWriteFailureLogged(t, h, "sigterm-flip", "")
}

// TS-02-08: a SUCCESSFUL registry write logs no error at all (the writer logs only on failure).
func TestSuccessfulWriteLogsNoError(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	h := captureLogs(t)

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if err := m.Stop("claude"); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if errs := h.errors(); len(errs) != 0 {
		t.Errorf("error log lines = %d %v, want none on the success path", len(errs), messages(errs))
	}
}
