package drive_test

import (
	"context"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/drive"
	"github.com/pvginkel/KubeCoder/worker/internal/headless"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// fakeInteractive is a scripted drive.Interactive (the tmux-manager side): List returns views (the
// summary-absent surface-③ half), ListLocal returns localViews (the summary-enriched localhost half)
// — two SEPARATE fields, so a test can prove each coordinator list reaches the right manager method
// and the summarizer never leaks onto ③. Stop records the names it was asked to stop; Status returns
// a fixed interactive snapshot for a known name or the unknown-session sentinel otherwise.
type fakeInteractive struct {
	views      []contracts.SessionView
	localViews []contracts.SessionView
	known      map[string]bool
	stopCalls  []string
}

func (f *fakeInteractive) List() contracts.SessionListResponse {
	return contracts.SessionListResponse{Sessions: f.views}
}

func (f *fakeInteractive) ListLocal() contracts.SessionListResponse {
	return contracts.SessionListResponse{Sessions: f.localViews}
}

func (f *fakeInteractive) Stop(name string) error {
	f.stopCalls = append(f.stopCalls, name)
	return nil
}

func (f *fakeInteractive) Status(name string) (contracts.StatusSnapshot, error) {
	if !f.known[name] {
		return contracts.StatusSnapshot{}, session.ErrUnknownSession
	}
	attached := true
	return contracts.StatusSnapshot{Name: name, Mode: contracts.SessionModeInteractive, Attached: &attached}, nil
}

// newCoordinator builds a coordinator over a real (empty) headless engine sharing ONE authority so
// IsHeadless dispatch is authoritative, with the state dir pointed at a t.TempDir() (Create writes a
// log file there). Returns the coordinator, the engine (to Create headless sessions), and the shared
// authority (so a test reserves an interactive name — as Manager.Start does — before a create, so the
// two kinds get distinct claude/claude-N names).
func newCoordinator(t *testing.T, fi *fakeInteractive) (*drive.Coordinator, *headless.Engine, *session.NameAuthority) {
	t.Helper()
	prev := session.SetStateDir(t.TempDir())
	t.Cleanup(func() { session.SetStateDir(prev) })
	authority := session.NewNameAuthority()
	engine := headless.NewEngine(&config.Config{WorkRoot: "/work", Env: contracts.WorkerEnvConfig{Cwd: "proj"}}, authority)
	return drive.New(fi, engine, authority), engine, authority
}

// TestListMergesBothKinds proves the unified list concatenates the interactive views and the live
// headless views, each carrying its mode, sorted by name.
func TestListMergesBothKinds(t *testing.T) {
	fi := &fakeInteractive{views: []contracts.SessionView{
		{Name: "claude", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning},
	}}
	c, engine, authority := newCoordinator(t, fi)
	// Reserve the interactive "claude" through the authority (as Manager.Start does) so the headless
	// create is handed claude-2, matching the fake's interactive "claude".
	authority.Allocate(contracts.SessionModeInteractive)
	engineName := mustCreate(t, engine)

	list := c.List()
	if len(list.Sessions) != 2 {
		t.Fatalf("List = %d sessions, want 2 (one interactive + one headless)", len(list.Sessions))
	}
	byName := map[string]contracts.SessionMode{}
	for _, v := range list.Sessions {
		byName[v.Name] = v.Mode
	}
	if byName["claude"] != contracts.SessionModeInteractive {
		t.Errorf("claude mode = %q, want interactive", byName["claude"])
	}
	if byName[engineName] != contracts.SessionModeHeadless {
		t.Errorf("%s mode = %q, want headless", engineName, byName[engineName])
	}
	// Sorted by name.
	if list.Sessions[0].Name > list.Sessions[1].Name {
		t.Errorf("list not sorted by name: %q then %q", list.Sessions[0].Name, list.Sessions[1].Name)
	}
}

// TestListLocalMergesBothKinds proves the LOCALHOST list is unified too (slice 087): it carries both
// kinds, each with its mode, and keeps the interactive half's summary — the enrichment that
// distinguishes it from the ③ list and that the unification must not lose. The headless view carries
// no summary (the engine has no transcript to summarize).
func TestListLocalMergesBothKinds(t *testing.T) {
	hint := "recent work"
	fi := &fakeInteractive{localViews: []contracts.SessionView{
		{Name: "claude", Mode: contracts.SessionModeInteractive, State: contracts.SessionStateRunning, Summary: &hint},
	}}
	c, engine, authority := newCoordinator(t, fi)
	// Reserve the interactive "claude" through the authority (as Manager.Start does) so the headless
	// create is handed claude-2, matching the fake's interactive "claude".
	authority.Allocate(contracts.SessionModeInteractive)
	engineName := mustCreate(t, engine)

	list := c.ListLocal()
	if len(list.Sessions) != 2 {
		t.Fatalf("ListLocal = %d sessions, want 2 (one interactive + one headless)", len(list.Sessions))
	}
	byName := map[string]contracts.SessionView{}
	for _, v := range list.Sessions {
		byName[v.Name] = v
	}
	if got := byName["claude"]; got.Mode != contracts.SessionModeInteractive {
		t.Errorf("claude mode = %q, want interactive", got.Mode)
	}
	if got := byName[engineName]; got.Mode != contracts.SessionModeHeadless {
		t.Errorf("%s mode = %q, want headless", engineName, got.Mode)
	}
	// The summary rides on the interactive view (the localhost list's whole point) and never on the
	// headless one.
	if got := byName["claude"].Summary; got == nil || *got != hint {
		t.Errorf("claude summary = %v, want %q (the localhost list stays summary-enriched)", got, hint)
	}
	if got := byName[engineName].Summary; got != nil {
		t.Errorf("%s summary = %q, want absent (the engine has no transcript to summarize)", engineName, *got)
	}
}

// TestListLocalOrdersMostRecentlyActiveFirst proves the merged localhost list is ordered
// most-recently-active first ACROSS both kinds — not by name (surface ③'s order) and not
// interactive-half-then-headless. The headless session's engine clock is `now`, so it must sort
// ahead of both interactive rows even though its name sorts last.
func TestListLocalOrdersMostRecentlyActiveFirst(t *testing.T) {
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	fi := &fakeInteractive{localViews: []contracts.SessionView{
		{Name: "aaa-older", Mode: contracts.SessionModeInteractive, LastActivityAt: older},
		{Name: "bbb-newer", Mode: contracts.SessionModeInteractive, LastActivityAt: newer},
	}}
	c, engine, _ := newCoordinator(t, fi)
	// The engine stamps lastRequest at create time (now), which is well after both fixture instants.
	engineName := mustCreate(t, engine)

	list := c.ListLocal()
	got := make([]string, 0, len(list.Sessions))
	for _, v := range list.Sessions {
		got = append(got, v.Name)
	}
	want := []string{engineName, "bbb-newer", "aaa-older"}
	if len(got) != len(want) {
		t.Fatalf("ListLocal order = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("ListLocal order = %v, want %v (most-recently-active first across BOTH kinds)", got, want)
		}
	}
}

// TestListLocalSummaryDoesNotLeakToSurface3 is the no-regression guard on the unification: the two
// coordinator lists must read DIFFERENT manager methods. ListLocal takes the summary-enriched half
// (ListLocal); List takes the summary-absent one (List), so the pod-IP list stays summary-absent for
// both kinds. Wiring ③ to the summarizer is the mistake this task could plausibly introduce.
func TestListLocalSummaryDoesNotLeakToSurface3(t *testing.T) {
	hint := "recent work"
	fi := &fakeInteractive{
		views: []contracts.SessionView{
			{Name: "claude", Mode: contracts.SessionModeInteractive},
		},
		localViews: []contracts.SessionView{
			{Name: "claude", Mode: contracts.SessionModeInteractive, Summary: &hint},
		},
	}
	c, engine, authority := newCoordinator(t, fi)
	authority.Allocate(contracts.SessionModeInteractive)
	mustCreate(t, engine)

	for _, v := range c.List().Sessions {
		if v.Summary != nil {
			t.Errorf("surface-③ List %s carries summary %q, want absent (the summarizer must not leak onto the pod-IP list)", v.Name, *v.Summary)
		}
	}
	local := c.ListLocal()
	found := false
	for _, v := range local.Sessions {
		if v.Name == "claude" && v.Summary != nil && *v.Summary == hint {
			found = true
		}
	}
	if !found {
		t.Errorf("ListLocal = %+v, want the interactive claude carrying its summary", local.Sessions)
	}
}

// TestListLocalEmptyIsNonNil proves the both-empty case (no registry rows AND no headless sessions)
// still serialises as {"sessions": []}, never null — the guarantee the handler had before the merge.
func TestListLocalEmptyIsNonNil(t *testing.T) {
	c, _, _ := newCoordinator(t, &fakeInteractive{})
	list := c.ListLocal()
	if list.Sessions == nil {
		t.Fatal("ListLocal sessions = nil, want a non-nil zero-length slice ({\"sessions\": []}, never null)")
	}
	if len(list.Sessions) != 0 {
		t.Fatalf("ListLocal = %d sessions, want 0", len(list.Sessions))
	}
}

// TestHeadlessKeepsEngineLastActivity guards the boundary of the transcript derivation (CT-05): it
// is the INTERACTIVE kind's answer only. A headless session is not in the registry and has no
// transcript to read — it keeps its own per-message engine clock (headless.Engine's lastRequest),
// and that value must reach the unified list and the unified status snapshot exactly as the engine
// produced it. The engine's own ListViews is the reference, so this compares the surface against the
// producer rather than restating a constant.
func TestHeadlessKeepsEngineLastActivity(t *testing.T) {
	fi := &fakeInteractive{}
	c, engine, _ := newCoordinator(t, fi)
	hName := mustCreate(t, engine)

	views := engine.ListViews()
	if len(views) != 1 {
		t.Fatalf("engine.ListViews = %d, want 1", len(views))
	}
	want := views[0].LastActivityAt
	if want.IsZero() {
		t.Fatal("engine produced a zero lastActivityAt; the reference must be a real instant")
	}

	list := c.List()
	if len(list.Sessions) != 1 {
		t.Fatalf("List = %d sessions, want 1 (the headless one)", len(list.Sessions))
	}
	if !list.Sessions[0].LastActivityAt.Equal(want) {
		t.Errorf("unified list %s lastActivityAt = %v, want the engine's clock %v (headless gets no transcript derivation)",
			hName, list.Sessions[0].LastActivityAt, want)
	}

	// The LOCALHOST list is the same merge over the same engine views, so the same rule binds there:
	// unifying it (slice 087) must not start deriving a headless row's clock from a transcript.
	local := c.ListLocal()
	if len(local.Sessions) != 1 {
		t.Fatalf("ListLocal = %d sessions, want 1 (the headless one)", len(local.Sessions))
	}
	if !local.Sessions[0].LastActivityAt.Equal(want) {
		t.Errorf("localhost list %s lastActivityAt = %v, want the engine's clock %v (headless gets no transcript derivation)",
			hName, local.Sessions[0].LastActivityAt, want)
	}

	// The status snapshot likewise carries the engine's clock. The reference is re-read AFTER the
	// call because GetSession advances lastRequest itself (engine.go: a status read is a "request",
	// which also defers the engine's idle-TTL reaper) — so the engine's value moves, and the point is
	// that the snapshot reports whatever the ENGINE says, never a stat of a transcript.
	snap, err := c.Status(context.Background(), hName, nil)
	if err != nil {
		t.Fatalf("Status(%s): %v", hName, err)
	}
	after := engine.ListViews()[0].LastActivityAt
	if !snap.LastActivityAt.Equal(after) {
		t.Errorf("status snapshot %s lastActivityAt = %v, want the engine's clock %v", hName, snap.LastActivityAt, after)
	}
}

// TestStatusDispatch proves a headless name routes to the engine snapshot (mode headless) and any
// other name routes to the interactive Status (mode interactive, attached).
func TestStatusDispatch(t *testing.T) {
	fi := &fakeInteractive{known: map[string]bool{"claude": true}}
	c, engine, authority := newCoordinator(t, fi)
	// Reserve interactive "claude" so the headless create gets claude-2 (distinct kinds, distinct
	// names), matching the fake's known interactive "claude".
	authority.Allocate(contracts.SessionModeInteractive)
	hName := mustCreate(t, engine)

	hs, err := c.Status(context.Background(), hName, nil)
	if err != nil {
		t.Fatalf("Status(%s): %v", hName, err)
	}
	if hs.Mode != contracts.SessionModeHeadless || hs.Status == nil {
		t.Errorf("headless status = %+v, want mode=headless with a status", hs)
	}

	is, err := c.Status(context.Background(), "claude", nil)
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if is.Mode != contracts.SessionModeInteractive || is.Attached == nil {
		t.Errorf("interactive status = %+v, want mode=interactive with attached", is)
	}

	// An unknown name (neither kind) surfaces the interactive unknown-session sentinel (→ 404).
	if _, err := c.Status(context.Background(), "ghost", nil); !session.IsUnknownSession(err) {
		t.Errorf("Status(ghost) err = %v, want ErrUnknownSession", err)
	}
}

// TestEndDispatch proves a headless name is torn down by the engine (its reservation released) and any
// other name goes to the interactive Stop; both idempotent for an unknown name.
func TestEndDispatch(t *testing.T) {
	fi := &fakeInteractive{}
	c, engine, _ := newCoordinator(t, fi)
	hName := mustCreate(t, engine)

	if err := c.End(hName); err != nil {
		t.Fatalf("End(%s): %v", hName, err)
	}
	// After the headless end, the name is released — a status now falls through to the interactive
	// side (unknown → sentinel), proving the engine no longer owns it.
	if _, err := c.Status(context.Background(), hName, nil); !session.IsUnknownSession(err) {
		t.Errorf("Status(%s) after End = %v, want the interactive unknown-session sentinel", hName, err)
	}

	if err := c.End("some-tmux"); err != nil {
		t.Fatalf("End(some-tmux): %v", err)
	}
	if len(fi.stopCalls) != 1 || fi.stopCalls[0] != "some-tmux" {
		t.Errorf("interactive Stop calls = %v, want [some-tmux]", fi.stopCalls)
	}
}

// mustCreate creates one headless session and returns its assigned name.
func mustCreate(t *testing.T, engine *headless.Engine) string {
	t.Helper()
	snap, err := engine.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("engine.Create: %v", err)
	}
	return snap.Name
}
