package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// fakeTitler is a scripted managerTitler: derivations maps a sessionId to the derivation the
// transcript would yield — the chain's OWN result plus the stat it was taken at — and a sessionId
// absent from it derives nothing at all (the no-transcript case). Title applies the production
// never-empty substitution over that, so a view path still sees the session name where the chain
// resolves none; the registry fold sees the unsubstituted result. It records every Title call so a
// test can assert every view path derives, and every Seed call so the boot-seed test can assert
// what reached the memo.
type fakeTitler struct {
	derivations map[string]TitleDerivation
	calls       int
	seeds       map[string]TitleDerivation
}

func (f *fakeTitler) Title(name, sessionId, cwd string) string {
	f.calls++
	if d, ok := f.derivations[sessionId]; ok && d.Title != "" {
		return d.Title
	}
	return name
}

func (f *fakeTitler) Derive(sessionId, cwd string) (TitleDerivation, bool) {
	d, ok := f.derivations[sessionId]
	return d, ok
}

func (f *fakeTitler) Seed(sessionId, cwd string, d TitleDerivation) {
	if f.seeds == nil {
		f.seeds = map[string]TitleDerivation{}
	}
	f.seeds[sessionId] = d
}

// seedTwo seeds a registry with two entries: "claude" (older) and "claude-2" (more recent),
// both running, and returns the manager wired with the fake titler + both names alive.
func seedTwo(t *testing.T, l *fakeLauncher, titler *fakeTitler) *Manager {
	t.Helper()
	m, _, _ := newManager(t, l)
	m.titler = titler
	older := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	newer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	state := contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: "/work/proj", LastActivityAt: older, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: "/work/proj", LastActivityAt: newer, Status: contracts.SessionRegistryStatusWasRunning},
	}}
	if err := WriteRegistry(state); err != nil {
		t.Fatal(err)
	}
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)
	return m
}

// TS-03-01: ListLocal carries each view's derived title — the transcript-derived one where the
// deriver resolves one, the session name where it does not — ordered most-recently-active first;
// was-running never surfaces.
func TestListLocalTitleAndOrder(t *testing.T) {
	l := newFakeLauncher()
	titler := &fakeTitler{derivations: map[string]TitleDerivation{"sess-b": {Title: "recent work"}}}
	m := seedTwo(t, l, titler)

	resp := m.ListLocal()
	if len(resp.Sessions) != 2 {
		t.Fatalf("ListLocal len = %d, want 2", len(resp.Sessions))
	}
	// most-recently-active first => claude-2 (newer) then claude.
	if resp.Sessions[0].Name != "claude-2" || resp.Sessions[1].Name != "claude" {
		t.Fatalf("order = [%s,%s], want [claude-2,claude]", resp.Sessions[0].Name, resp.Sessions[1].Name)
	}
	if resp.Sessions[0].Title != "recent work" {
		t.Fatalf("claude-2 title = %q, want \"recent work\"", resp.Sessions[0].Title)
	}
	if resp.Sessions[1].Title != "claude" {
		t.Fatalf("claude title = %q, want the session name", resp.Sessions[1].Title)
	}
	// State derived from tmux liveness; was-running never surfaces.
	for _, v := range resp.Sessions {
		if v.State != contracts.SessionStateRunning {
			t.Fatalf("%s state = %s, want running (both alive)", v.Name, v.State)
		}
	}
}

// The inversion of the retired summary split (slice 126): List — the surface-③ half — derives the
// title through the SAME seam ListLocal does, so both lists carry it and the title travels north.
// There is no summary-absent list any more.
func TestListAndListLocalBothCarryTitle(t *testing.T) {
	l := newFakeLauncher()
	titler := &fakeTitler{derivations: map[string]TitleDerivation{"sess-a": {Title: "x"}, "sess-b": {Title: "y"}}}
	m := seedTwo(t, l, titler)

	for _, v := range m.List().Sessions {
		if v.Title == "" {
			t.Fatalf("List view %s carries no title, want one on EVERY view", v.Name)
		}
	}
	if titler.calls == 0 {
		t.Fatal("List never called the titler; the surface-③ list must derive the title")
	}
	for _, v := range m.ListLocal().Sessions {
		if v.Title == "" {
			t.Fatalf("ListLocal view %s carries no title, want one on EVERY view", v.Name)
		}
	}
}

// TS-03-03: Status(known) returns the interactive unified snapshot — mode interactive, name/cwd from
// the registry, the derived title, and `attached` from the daemon-side attach detection (the
// injected seam); an unknown name returns ErrUnknownSession (the server maps it to 404). No
// headless fields.
func TestStatusInteractive(t *testing.T) {
	l := newFakeLauncher()
	m := seedTwo(t, l, &fakeTitler{derivations: map[string]TitleDerivation{"sess-a": {Title: "fix the auth flow"}}})
	l.setAttached("claude", true) // a tmux client is attached to claude, not claude-2

	snap, err := m.Status("claude")
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if snap.Name != "claude" || snap.Mode != contracts.SessionModeInteractive {
		t.Fatalf("Status(claude) = %+v, want name=claude mode=interactive", snap)
	}
	if snap.Title != "fix the auth flow" {
		t.Errorf("Status(claude).Title = %q, want the derived title", snap.Title)
	}
	if snap.Attached == nil || !*snap.Attached {
		t.Errorf("Status(claude).Attached = %v, want true (a client is attached)", snap.Attached)
	}
	if snap.Status != nil || snap.Turn != nil || snap.SessionId != nil {
		t.Errorf("Status(claude) carries headless fields, want none: %+v", snap)
	}

	snap2, err := m.Status("claude-2")
	if err != nil {
		t.Fatalf("Status(claude-2): %v", err)
	}
	if snap2.Title != "claude-2" {
		t.Errorf("Status(claude-2).Title = %q, want the session name (no transcript title)", snap2.Title)
	}
	if snap2.Attached == nil || *snap2.Attached {
		t.Errorf("Status(claude-2).Attached = %v, want false (no client attached)", snap2.Attached)
	}

	if _, err := m.Status("nope"); !IsUnknownSession(err) {
		t.Fatalf("Status(nope) err = %v, want ErrUnknownSession", err)
	}
}

// reentrantTitler re-enters the manager during Title (trackedNames takes m.mu), so it proves the
// caller runs the derivation OFF the manager mutex — if the derivation still held m.mu, the
// re-entrant read would deadlock. It calls trackedNames rather than a view path because a view
// path would re-enter the derivation itself and recurse forever (the reentrantActivity idiom,
// lastactivity_test.go).
type reentrantTitler struct {
	m *Manager
	// derived is what Derive reports after re-entering the manager exactly as Title does — the
	// registry fold's derivation is the fourth path that must run off the mutex.
	derived TitleDerivation
}

func (r *reentrantTitler) Title(name, sessionId, cwd string) string {
	r.m.trackedNames() // re-enter the manager; deadlocks if the caller still holds m.mu
	return "title:" + name
}

func (r *reentrantTitler) Derive(sessionId, cwd string) (TitleDerivation, bool) {
	r.m.trackedNames() // re-enter the manager; deadlocks if the caller still holds m.mu
	return r.derived, true
}

func (r *reentrantTitler) Seed(string, string, TitleDerivation) {}

// WK-08 for the title derivation, on ALL FOUR manager paths that take one — the three view
// surfaces plus the turn-boundary fold, whose write is what puts the derivation on the row. It is
// the companion of TestLastActivityDerivedOffTheManagerMutex, which guards the view surfaces for
// the OTHER transcript read. A structural guard, not a timing one: a derivation under the lock hangs the
// re-entrant read forever, and -race would never catch it (lock-hold duration is not a data
// race). The title derivation is a whole-file read, so holding m.mu across it would be a worse
// regression than the bounded read this guard was first written for.
func TestTitleDerivedOffTheManagerMutex(t *testing.T) {
	for _, tc := range []struct {
		name  string
		drive func(*Manager) string
	}{
		{"List", func(m *Manager) string { return m.List().Sessions[0].Title }},
		{"ListLocal", func(m *Manager) string { return m.ListLocal().Sessions[0].Title }},
		{"Status", func(m *Manager) string { snap, _ := m.Status("claude"); return snap.Title }},
		{"FoldDisplayFields", func(m *Manager) string {
			m.FoldDisplayFields()
			return *ReadRegistry().Sessions[0].Title
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			l := newFakeLauncher()
			m, _, _ := newManager(t, l)
			m.titler = &reentrantTitler{m: m, derived: TitleDerivation{Title: "title:claude", Size: 1}}
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
				{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
			}})
			l.setAlive("claude", true)

			done := make(chan string, 1)
			go func() { done <- tc.drive(m) }()
			select {
			case title := <-done:
				if title != "title:claude" {
					t.Fatalf("%s title = %q, want the fake's derived value", tc.name, title)
				}
			case <-time.After(2 * time.Second):
				t.Fatalf("%s deadlocked — the title derivation must run OFF the manager mutex (WK-08)", tc.name)
			}
		})
	}
}

// The R4 outcome observed end-to-end on the daemon side: the PRODUCTION titler (no fake) over a
// home holding no transcript at all still yields a non-empty title — the session name — on every
// manager surface. The kc renderings print the wire title verbatim (list_test.go, cli_test.go,
// headless_test.go), so this is the whole fallback chain a label-less session rides.
func TestNoTranscriptStillTitlesEverySurface(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	cfg.Home = t.TempDir() // no transcript anywhere under this home
	m.titler = NewTranscriptTitler(cfg)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)

	if got := m.List().Sessions[0].Title; got != "claude" {
		t.Errorf("List title = %q, want the session name", got)
	}
	if got := m.ListLocal().Sessions[0].Title; got != "claude" {
		t.Errorf("ListLocal title = %q, want the session name", got)
	}
	snap, err := m.Status("claude")
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if snap.Title != "claude" {
		t.Errorf("Status title = %q, want the session name", snap.Title)
	}
}

// The production manager wires the transcript titler by default (NewManager), so every surface
// derives the title without a caller opting in — the mirror of TestNewManagerWiresTranscriptActivity.
func TestNewManagerWiresTranscriptTitler(t *testing.T) {
	useStateDir(t, t.TempDir())
	m := NewManager(&config.Config{Home: "/home/agent"}, newFakeLauncher(), NewReportHolder())
	titler, ok := m.titler.(*TranscriptTitler)
	if !ok {
		t.Fatalf("NewManager titler = %T, want *TranscriptTitler", m.titler)
	}
	if titler.home != "/home/agent" {
		t.Errorf("titler home = %q, want the config's Home", titler.home)
	}
}
