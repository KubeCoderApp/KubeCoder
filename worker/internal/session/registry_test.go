package session

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// useStateDir points the private state dir at dir for the duration of the test, restoring the prior
// value on cleanup. In-package tests use it so the registry reads/writes a t.TempDir() and never
// touch the real /var/lib/kubecoder-worker.
func useStateDir(t *testing.T, dir string) {
	t.Helper()
	prev := SetStateDir(dir)
	t.Cleanup(func() { SetStateDir(prev) })
}

// seedRegistry points the private state dir at a t.TempDir() (restored on cleanup) and writes a
// RuntimeState to runtime-state.json there (the worker-equivalent of staging a registry file).
func seedRegistry(t *testing.T, state contracts.RuntimeState) {
	t.Helper()
	useStateDir(t, t.TempDir())
	if err := WriteRegistry(state); err != nil {
		t.Fatalf("seedRegistry: %v", err)
	}
}

// seedRawRegistry is seedRegistry's raw-bytes twin: it stages runtime-state.json verbatim,
// bypassing the typed WriteRegistry, which is the only way to put a shape on disk that the current
// contracts model cannot produce (a row written by an older worker).
func seedRawRegistry(t *testing.T, body string) {
	t.Helper()
	useStateDir(t, t.TempDir())
	if err := os.WriteFile(RegistryPath(), []byte(body), 0o644); err != nil {
		t.Fatalf("seedRawRegistry: %v", err)
	}
}

func TestRegistryRoundTrip(t *testing.T) { // TS-01-01
	useStateDir(t, t.TempDir())
	now := time.Date(2026, 6, 16, 18, 40, 11, 0, time.UTC)
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "8c1f", Cwd: "proj", LastActivityAt: now, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "9d2a", Cwd: "proj", LastActivityAt: now, Status: contracts.SessionRegistryStatusRunning},
	}}
	if err := WriteRegistry(state); err != nil {
		t.Fatalf("WriteRegistry: %v", err)
	}

	got := ReadRegistry()
	if len(got.Sessions) != 2 {
		t.Fatalf("sessions = %d, want 2", len(got.Sessions))
	}
	for i, want := range state.Sessions {
		g := got.Sessions[i]
		if g.Name != want.Name || g.SessionId != want.SessionId || g.Cwd != want.Cwd || g.Status != want.Status {
			t.Errorf("entry %d = %+v, want %+v", i, g, want)
		}
		if !g.LastActivityAt.Equal(want.LastActivityAt) {
			t.Errorf("entry %d lastActivityAt = %v, want %v", i, g.LastActivityAt, want.LastActivityAt)
		}
	}
}

// TS-03-01: the registry resolves under the FIXED /var/lib/kubecoder-worker state dir (not WorkRoot,
// not an env var) — the default before any test override.
func TestRegistryPathIsFixedStateDir(t *testing.T) {
	if got, want := RegistryPath(), "/var/lib/kubecoder-worker/runtime-state.json"; got != want {
		t.Errorf("RegistryPath() = %q, want the fixed %q", got, want)
	}
}

// TS-03-02: the registry file lives under the (overridden) state dir and round-trips atomically.
func TestRegistryUnderStateDirSeam(t *testing.T) {
	dir := t.TempDir()
	useStateDir(t, dir)
	if err := WriteRegistry(contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}}); err != nil {
		t.Fatalf("WriteRegistry: %v", err)
	}
	if RegistryPath() != filepath.Join(dir, "runtime-state.json") {
		t.Errorf("registry path = %q, want under the state-dir seam %q", RegistryPath(), dir)
	}
	if _, err := os.Stat(filepath.Join(dir, "runtime-state.json")); err != nil {
		t.Errorf("registry file not under the state-dir seam: %v", err)
	}
}

func TestRegistryWriteAtomicNoTmpLeftover(t *testing.T) { // TS-01-02
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	if _, err := os.Stat(RegistryPath() + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("leftover .tmp file should not exist")
	}
}

func TestRegistryEmptyOnMissing(t *testing.T) { // TS-01-03
	useStateDir(t, t.TempDir())
	got := ReadRegistry()
	if len(got.Sessions) != 0 {
		t.Errorf("sessions = %d, want 0 (empty on missing)", len(got.Sessions))
	}
}

func TestRegistryEmptyOnMalformed(t *testing.T) { // TS-01-04
	useStateDir(t, t.TempDir())
	p := RegistryPath()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("{not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	got := ReadRegistry()
	if len(got.Sessions) != 0 {
		t.Errorf("sessions = %d, want 0 (empty on malformed)", len(got.Sessions))
	}
}

func TestFoldReportOverwritesIdAndTimestamp(t *testing.T) { // TS-01-05
	old := time.Date(2026, 6, 16, 18, 0, 0, 0, time.UTC)
	entry := contracts.SessionEntry{
		Name:           "claude",
		SessionId:      "old-id",
		Cwd:            "/work/proj",
		LastActivityAt: old,
		Status:         contracts.SessionRegistryStatusRunning,
	}
	// Report carries no cwd: the seeded cwd is preserved (only id + timestamp fold here).
	FoldReport(&entry, Report{SessionId: "new-id", LastActivityAt: "2026-06-16T18:40:11Z"})

	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id", entry.SessionId)
	}
	if entry.LastActivityAt.Equal(old) {
		t.Errorf("lastActivityAt not refined from report")
	}
	if entry.Name != "claude" || entry.Cwd != "/work/proj" || entry.Status != contracts.SessionRegistryStatusRunning {
		t.Errorf("name/cwd/status changed unexpectedly: %+v", entry)
	}
}

// TS-02-01 (WK-02): a present report folds its absolute cwd VERBATIM (a mid-session cd) along with
// the id + timestamp.
func TestFoldReportFoldsCwd(t *testing.T) {
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning}
	FoldReport(&entry, Report{SessionId: "new-id", Cwd: "/work/proj/sub", LastActivityAt: "2026-06-16T18:40:11Z"})
	if entry.Cwd != "/work/proj/sub" {
		t.Errorf("cwd = %q, want /work/proj/sub (folded report cwd verbatim)", entry.Cwd)
	}
	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id", entry.SessionId)
	}
}

// TS-02-02 (WK-02 guard): a present report with an EMPTY cwd does NOT clobber the seeded cwd (the
// id still folds).
func TestFoldReportEmptyCwdKeepsSeed(t *testing.T) {
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning}
	FoldReport(&entry, Report{SessionId: "new-id", Cwd: "", LastActivityAt: "2026-06-16T18:40:11Z"})
	if entry.Cwd != "/work/proj" {
		t.Errorf("cwd = %q, want /work/proj (empty report cwd must not clobber the seed)", entry.Cwd)
	}
	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id (id still folds)", entry.SessionId)
	}
}

func TestFoldReportAbsentIsNoOp(t *testing.T) { // TS-02-03 (absent half)
	old := time.Date(2026, 6, 16, 18, 0, 0, 0, time.UTC)
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", LastActivityAt: old}
	FoldReport(&entry, Report{}) // no report -> zero Report
	if entry.SessionId != "old-id" || entry.Cwd != "/work/proj" || !entry.LastActivityAt.Equal(old) {
		t.Errorf("zero report should be a no-op, got %+v", entry)
	}
}

func TestSoleWriterReportNeverIsRegistry(t *testing.T) { // TS-01-06
	useStateDir(t, t.TempDir())
	// A hook report sits only in the holder; it must never appear as runtime-state.json.
	holder := NewReportHolder()
	holder.Put("claude", Report{SessionId: "hook-id", LastActivityAt: "2026-06-16T18:40:11Z"})
	if ReadRegistry().Sessions != nil {
		t.Errorf("registry must be empty until the worker writes it (a report is not the registry)")
	}

	// The worker is the only writer of the registry; folding the report lands only its values.
	entry := contracts.SessionEntry{Name: "claude", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning}
	report, _ := holder.Read("claude")
	FoldReport(&entry, report)
	if err := WriteRegistry(contracts.RuntimeState{Sessions: []contracts.SessionEntry{entry}}); err != nil {
		t.Fatalf("WriteRegistry: %v", err)
	}

	got := ReadRegistry()
	if len(got.Sessions) != 1 || got.Sessions[0].SessionId != "hook-id" {
		t.Errorf("folded registry = %+v, want one entry with hook-id", got.Sessions)
	}
}

func TestLowestFreeNameEmpty(t *testing.T) { // TS-02-01
	if got := LowestFreeName(contracts.RuntimeState{}); got != "claude" {
		t.Errorf("LowestFreeName(empty) = %q, want claude", got)
	}
}

func TestLowestFreeNameClaudeTaken(t *testing.T) { // TS-02-02
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{{Name: "claude"}}}
	if got := LowestFreeName(state); got != "claude-2" {
		t.Errorf("LowestFreeName = %q, want claude-2", got)
	}
}

func TestLowestFreeNameFillsGap(t *testing.T) { // TS-02-03
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{{Name: "claude"}, {Name: "claude-3"}}}
	if got := LowestFreeName(state); got != "claude-2" {
		t.Errorf("LowestFreeName = %q, want claude-2 (fills the gap)", got)
	}
}

func TestRecordedNameSurvivesReadBack(t *testing.T) { // TS-02-04
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", Status: contracts.SessionRegistryStatusRunning},
	}})
	got := ReadRegistry()
	// A new start must not regenerate an existing name; the next free is claude-3.
	if next := LowestFreeName(got); next != "claude-3" {
		t.Errorf("next name = %q, want claude-3 (names recorded, never regenerated)", next)
	}
	if got.Sessions[0].Name != "claude" || got.Sessions[1].Name != "claude-2" {
		t.Errorf("names not preserved across read-back: %+v", got.Sessions)
	}
}
