package drive_test

import (
	"context"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/drive"
	"github.com/pvginkel/KubeCoder/worker/internal/headless"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// fakeInteractive is a scripted drive.Interactive (the tmux-manager side): List returns Views, Stop
// records the names it was asked to stop, Status returns a fixed interactive snapshot for a known
// name or the unknown-session sentinel otherwise.
type fakeInteractive struct {
	views     []contracts.SessionView
	known     map[string]bool
	stopCalls []string
}

func (f *fakeInteractive) List() contracts.SessionListResponse {
	return contracts.SessionListResponse{Sessions: f.views}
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

// TestHeadlessKeepsEngineLastActivity guards the boundary of the transcript-mtime derivation: it is
// the INTERACTIVE kind's answer only. A headless session is not in the registry and has no
// transcript to stat — it keeps its own per-message engine clock (headless.Engine's lastRequest),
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
