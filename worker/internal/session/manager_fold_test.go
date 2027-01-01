package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// The stat a fold fixture's derivation carries. It is a real instant and a real byte count so a
// stored row is indistinguishable from one a live derivation wrote — the boot seed's whole point.
var (
	foldMtime = time.Date(2026, 6, 19, 14, 29, 58, 0, time.UTC)
	foldSize  = int64(4096)
)

// scriptedActivity is a scripted lastActivityDeriver: it answers `at` for every session when one is
// set, and the caller's own fallback otherwise — the shape of a transcript that resolves nothing.
type scriptedActivity struct{ at time.Time }

func (s scriptedActivity) LastActivity(sessionId, cwd string, fallback time.Time) time.Time {
	if s.at.IsZero() {
		return fallback
	}
	return s.at
}

// foldManager wires a manager over one running row (claude / sess-a) with both transcript reads
// scripted, and returns it with the poke counter the write funnel increments.
func foldManager(t *testing.T, titler *fakeTitler, activity lastActivityDeriver) (*Manager, *int) {
	t.Helper()
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	m.titler = titler
	m.activity = activity
	pokes := 0
	m.statusSignal = func() { pokes++ }
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	return m, &pokes
}

// The fold's outcome: the turn's derived title, the stat that dates it and the derived
// lastActivityAt all reach the row, and the write's own poke is the boundary's single signal.
func TestFoldWritesTheDerivedDisplayFields(t *testing.T) {
	titler := &fakeTitler{derivations: map[string]TitleDerivation{
		"sess-a": {Title: "fix the auth flow", Mtime: foldMtime, Size: foldSize},
	}}
	m, pokes := foldManager(t, titler, scriptedActivity{at: transcriptTs})

	if !m.FoldDisplayFields() {
		t.Fatal("FoldDisplayFields reported no write over a row whose derivation moved")
	}
	row := ReadRegistry().Sessions[0]
	if row.Title == nil || *row.Title != "fix the auth flow" {
		t.Errorf("stored title = %v, want the derived label", row.Title)
	}
	if row.TranscriptMtime == nil || !row.TranscriptMtime.Equal(foldMtime) {
		t.Errorf("stored transcriptMtime = %v, want %v", row.TranscriptMtime, foldMtime)
	}
	if row.TranscriptSize == nil || int64(*row.TranscriptSize) != foldSize {
		t.Errorf("stored transcriptSize = %v, want %d", row.TranscriptSize, foldSize)
	}
	if !row.LastActivityAt.Equal(transcriptTs) {
		t.Errorf("stored lastActivityAt = %v, want the derived %v (not the seed)", row.LastActivityAt, transcriptTs)
	}
	if *pokes != 1 {
		t.Errorf("pokes = %d, want the sole registry writer's one (D126)", *pokes)
	}
}

// An idle boundary — a transcript whose derivation resolves what the row already holds — writes
// nothing and pokes nothing, which is what makes the route's own poke the no-change fallback rather
// than a second signal.
func TestFoldWritesNothingWhenNothingMoved(t *testing.T) {
	titler := &fakeTitler{derivations: map[string]TitleDerivation{
		"sess-a": {Title: "fix the auth flow", Mtime: foldMtime, Size: foldSize},
	}}
	m, pokes := foldManager(t, titler, scriptedActivity{at: transcriptTs})
	if !m.FoldDisplayFields() {
		t.Fatal("the first fold must write")
	}
	before := ReadRegistry()

	if m.FoldDisplayFields() {
		t.Error("the second fold reported a write over an unmoved row")
	}
	if *pokes != 1 {
		t.Errorf("pokes = %d, want 1 — an unmoved fold neither writes nor pokes", *pokes)
	}
	after := ReadRegistry()
	if *after.Sessions[0].Title != *before.Sessions[0].Title || !after.Sessions[0].LastActivityAt.Equal(before.Sessions[0].LastActivityAt) {
		t.Errorf("row moved across an unmoved fold: %+v -> %+v", before.Sessions[0], after.Sessions[0])
	}
}

// What the row stores is the DERIVATION's own result: a chain resolving no label leaves `title`
// absent — the reader substitutes the name, so a rename still moves the fallback — while the stat
// is written anyway, because a derivation that resolved nothing is still a derivation to date.
func TestFoldStoresTheDerivationsOwnResult(t *testing.T) {
	titler := &fakeTitler{derivations: map[string]TitleDerivation{
		"sess-a": {Title: "", Mtime: foldMtime, Size: foldSize},
	}}
	m, _ := foldManager(t, titler, scriptedActivity{})

	if !m.FoldDisplayFields() {
		t.Fatal("a first derivation must write its stat even when it resolves no label")
	}
	row := ReadRegistry().Sessions[0]
	if row.Title != nil {
		t.Errorf("stored title = %q, want absent — the name substitution is the reader's", *row.Title)
	}
	if row.TranscriptMtime == nil || row.TranscriptSize == nil {
		t.Error("a label-less derivation must still store its stat, or the boot seed re-parses it")
	}
	if got := m.List().Sessions[0].Title; got != "claude" {
		t.Errorf("view title = %q, want the session name", got)
	}

	// A transcript that cannot be stat'd at all derives nothing, so the last real derivation stands
	// rather than being cleared by a miss.
	m.titler = &fakeTitler{}
	if m.FoldDisplayFields() {
		t.Error("a fold that derived nothing reported a write")
	}
	if ReadRegistry().Sessions[0].TranscriptMtime == nil {
		t.Error("a derivation-less fold cleared the stored stat")
	}
}

// The SIGTERM flip stays the pod's LAST registry mutation: a hook landing during tmux teardown is
// declined under the same lock the flip raised the mark under, exactly as the boot restore is.
func TestFoldDeclinesUnderTheShutdownMark(t *testing.T) {
	titler := &fakeTitler{derivations: map[string]TitleDerivation{
		"sess-a": {Title: "a late turn", Mtime: foldMtime, Size: foldSize},
	}}
	m, pokes := foldManager(t, titler, scriptedActivity{at: transcriptTs})
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	flipped := *pokes

	if m.FoldDisplayFields() {
		t.Error("a fold under the shutdown mark reported a write")
	}
	row := ReadRegistry().Sessions[0]
	if row.Title != nil {
		t.Errorf("stored title = %q, want none — the flip must be the last mutation", *row.Title)
	}
	if !row.LastActivityAt.Equal(registryTs) {
		t.Errorf("stored lastActivityAt = %v, want the pre-flip %v", row.LastActivityAt, registryTs)
	}
	if *pokes != flipped {
		t.Errorf("pokes = %d, want the flip's %d — a declined fold writes nothing to poke about", *pokes, flipped)
	}
}

// keyMovingTitler rewrites the row's transcript keys from INSIDE the off-lock derivation — the
// report fold (a sessionId arriving) or a mid-session cd landing in exactly the gap the fold derives
// in. It writes the registry directly rather than through the manager: the fold holds no lock there,
// which is the whole point of the gap.
type keyMovingTitler struct {
	t         *testing.T
	sessionId string
}

func (k *keyMovingTitler) Title(name, sessionId, cwd string) string { return name }

func (k *keyMovingTitler) Seed(string, string, TitleDerivation) {}

func (k *keyMovingTitler) Derive(sessionId, cwd string) (TitleDerivation, bool) {
	state := ReadRegistry()
	state.Sessions[0].SessionId = k.sessionId
	if err := WriteRegistry(state); err != nil {
		k.t.Fatal(err)
	}
	return TitleDerivation{Title: "derived under the OLD id", Mtime: foldMtime, Size: foldSize}, true
}

// A derivation is never written onto a row that moved to a different transcript while it ran: the
// persist re-reads the registry and requires the transcript keys it derived under to still match,
// so the stale answer is dropped and the next boundary folds the row afresh.
func TestFoldSkipsARowWhoseTranscriptKeysMoved(t *testing.T) {
	m, pokes := foldManager(t, nil, scriptedActivity{at: transcriptTs})
	m.titler = &keyMovingTitler{t: t, sessionId: "sess-reported"}

	if m.FoldDisplayFields() {
		t.Error("a fold over a row whose sessionId moved reported a write")
	}
	row := ReadRegistry().Sessions[0]
	if row.Title != nil {
		t.Errorf("stored title = %q, want none — the derivation was taken under the old id", *row.Title)
	}
	if !row.LastActivityAt.Equal(registryTs) {
		t.Errorf("stored lastActivityAt = %v, want the untouched %v", row.LastActivityAt, registryTs)
	}
	if *pokes != 0 {
		t.Errorf("pokes = %d, want 0", *pokes)
	}
}

// The boot seed hands the next process every derivation the registry can qualify — the stored
// triple, verbatim — and skips the rows it cannot: a row missing either half of the stat pair (a
// registry written before the fields existed) is left to re-derive rather than seeded against a
// stat nobody took.
func TestSeedTitleMemoPrimesFromTheStoredRows(t *testing.T) {
	titler := &fakeTitler{}
	m, _ := foldManager(t, titler, scriptedActivity{})
	title, size := "fix the auth flow", int(foldSize)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusWasRunning,
			Title: &title, TranscriptMtime: &foldMtime, TranscriptSize: &size},
		{Name: "claude-2", SessionId: "sess-b", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusWasRunning,
			TranscriptMtime: &foldMtime, TranscriptSize: &size},
		{Name: "claude-3", SessionId: "sess-c", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusWasRunning,
			Title: &title},
	}})

	m.SeedTitleMemo()

	if len(titler.seeds) != 2 {
		t.Fatalf("seeded %d rows, want the 2 the registry can qualify: %+v", len(titler.seeds), titler.seeds)
	}
	if got := titler.seeds["sess-a"]; got.Title != title || got.Size != foldSize || !got.Mtime.Equal(foldMtime) {
		t.Errorf("sess-a seeded with %+v, want the stored triple verbatim", got)
	}
	// A row storing a stat but no title seeded the derivation's own empty result, which is what the
	// next process must re-serve rather than re-parse for.
	if got := titler.seeds["sess-b"]; got.Title != "" || !got.Mtime.Equal(foldMtime) {
		t.Errorf("sess-b seeded with %+v, want a dated derivation carrying no title", got)
	}
	if _, ok := titler.seeds["sess-c"]; ok {
		t.Error("a row with no stat was seeded — it cannot be qualified, so it must re-derive")
	}
}
