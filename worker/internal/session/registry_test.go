package session

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// seedRegistry writes a RuntimeState directly to disk under workRoot (the worker-equivalent
// of staging a registry file).
func seedRegistry(t *testing.T, workRoot string, state contracts.RuntimeState) {
	t.Helper()
	if err := WriteRegistry(workRoot, state); err != nil {
		t.Fatalf("seedRegistry: %v", err)
	}
}

// stageMarker writes a per-session-name marker the way the SessionStart hook would.
func stageMarker(t *testing.T, workRoot, name string, m Marker) {
	t.Helper()
	p := MarkerPath(workRoot, name)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	data, _ := json.Marshal(m)
	if err := os.WriteFile(p, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestRegistryRoundTrip(t *testing.T) { // TS-01-01
	workRoot := t.TempDir()
	now := time.Date(2026, 6, 16, 18, 40, 11, 0, time.UTC)
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "8c1f", Cwd: "proj", LastActivityAt: now, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "9d2a", Cwd: "proj", LastActivityAt: now, Status: contracts.SessionRegistryStatusRunning},
	}}
	seedRegistry(t, workRoot, state)

	got := ReadRegistry(workRoot)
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

func TestRegistryWriteAtomicNoTmpLeftover(t *testing.T) { // TS-01-02
	workRoot := t.TempDir()
	seedRegistry(t, workRoot, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	if _, err := os.Stat(RegistryPath(workRoot) + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("leftover .tmp file should not exist")
	}
}

func TestRegistryEmptyOnMissing(t *testing.T) { // TS-01-03
	workRoot := t.TempDir()
	got := ReadRegistry(workRoot)
	if len(got.Sessions) != 0 {
		t.Errorf("sessions = %d, want 0 (empty on missing)", len(got.Sessions))
	}
}

func TestRegistryEmptyOnMalformed(t *testing.T) { // TS-01-04
	workRoot := t.TempDir()
	p := RegistryPath(workRoot)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("{not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	got := ReadRegistry(workRoot)
	if len(got.Sessions) != 0 {
		t.Errorf("sessions = %d, want 0 (empty on malformed)", len(got.Sessions))
	}
}

func TestFoldMarkerOverwritesIdAndTimestamp(t *testing.T) { // TS-01-05
	old := time.Date(2026, 6, 16, 18, 0, 0, 0, time.UTC)
	entry := contracts.SessionEntry{
		Name:           "claude",
		SessionId:      "old-id",
		Cwd:            "/work/proj",
		LastActivityAt: old,
		Status:         contracts.SessionRegistryStatusRunning,
	}
	// Marker carries no cwd: the seeded cwd is preserved (only id + timestamp fold here).
	FoldMarker(&entry, Marker{SessionId: "new-id", LastActivityAt: "2026-06-16T18:40:11Z"})

	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id", entry.SessionId)
	}
	if entry.LastActivityAt.Equal(old) {
		t.Errorf("lastActivityAt not refined from marker")
	}
	if entry.Name != "claude" || entry.Cwd != "/work/proj" || entry.Status != contracts.SessionRegistryStatusRunning {
		t.Errorf("name/cwd/status changed unexpectedly: %+v", entry)
	}
}

// TS-02-01 (WK-02): a present marker folds its absolute cwd VERBATIM (a mid-session cd) along with
// the id + timestamp.
func TestFoldMarkerFoldsCwd(t *testing.T) {
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning}
	FoldMarker(&entry, Marker{SessionId: "new-id", Cwd: "/work/proj/sub", LastActivityAt: "2026-06-16T18:40:11Z"})
	if entry.Cwd != "/work/proj/sub" {
		t.Errorf("cwd = %q, want /work/proj/sub (folded marker cwd verbatim)", entry.Cwd)
	}
	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id", entry.SessionId)
	}
}

// TS-02-02 (WK-02 guard): a present marker with an EMPTY cwd does NOT clobber the seeded cwd (the
// id still folds).
func TestFoldMarkerEmptyCwdKeepsSeed(t *testing.T) {
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning}
	FoldMarker(&entry, Marker{SessionId: "new-id", Cwd: "", LastActivityAt: "2026-06-16T18:40:11Z"})
	if entry.Cwd != "/work/proj" {
		t.Errorf("cwd = %q, want /work/proj (empty marker cwd must not clobber the seed)", entry.Cwd)
	}
	if entry.SessionId != "new-id" {
		t.Errorf("sessionId = %q, want new-id (id still folds)", entry.SessionId)
	}
}

func TestFoldMarkerAbsentIsNoOp(t *testing.T) { // TS-02-03 (absent half)
	old := time.Date(2026, 6, 16, 18, 0, 0, 0, time.UTC)
	entry := contracts.SessionEntry{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", LastActivityAt: old}
	FoldMarker(&entry, Marker{}) // no marker on disk -> zero Marker
	if entry.SessionId != "old-id" || entry.Cwd != "/work/proj" || !entry.LastActivityAt.Equal(old) {
		t.Errorf("zero marker should be a no-op, got %+v", entry)
	}
}

func TestSoleWriterMarkerNeverIsRegistry(t *testing.T) { // TS-01-06
	workRoot := t.TempDir()
	// A hook writes only a marker; it must never appear as runtime-state.json.
	stageMarker(t, workRoot, "claude", Marker{SessionId: "hook-id", LastActivityAt: "2026-06-16T18:40:11Z"})
	if ReadRegistry(workRoot).Sessions != nil {
		t.Errorf("registry must be empty until the worker writes it (marker is not the registry)")
	}

	// The worker is the only writer of the registry; folding the marker lands only its values.
	entry := contracts.SessionEntry{Name: "claude", Cwd: "proj", Status: contracts.SessionRegistryStatusRunning}
	FoldMarker(&entry, ReadMarker(workRoot, "claude"))
	seedRegistry(t, workRoot, contracts.RuntimeState{Sessions: []contracts.SessionEntry{entry}})

	got := ReadRegistry(workRoot)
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
	workRoot := t.TempDir()
	seedRegistry(t, workRoot, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", Status: contracts.SessionRegistryStatusRunning},
	}})
	got := ReadRegistry(workRoot)
	// A new start must not regenerate an existing name; the next free is claude-3.
	if next := LowestFreeName(got); next != "claude-3" {
		t.Errorf("next name = %q, want claude-3 (names recorded, never regenerated)", next)
	}
	if got.Sessions[0].Name != "claude" || got.Sessions[1].Name != "claude-2" {
		t.Errorf("names not preserved across read-back: %+v", got.Sessions)
	}
}
