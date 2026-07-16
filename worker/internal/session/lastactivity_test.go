package session

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
)

// The three instants the tests below discriminate between. registryTs is what the SessionStart hook
// wrote (the fallback); transcriptTs is when the last MESSAGE landed (the answer). They are
// deliberately far apart so a surface that returned the wrong one cannot pass by coincidence.
var (
	registryTs   = time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	transcriptTs = time.Date(2026, 6, 19, 14, 30, 0, 0, time.UTC)
)

// touchTranscript writes a transcript for sessionId under absCwd's D041 dir and stamps it with mtime
// — a REAL file with a REAL mtime under t.TempDir(). The filesystem is a controlled component
// (worker/docs/testing.md), so the derivation is exercised against a real stat, not a fake FS.
func touchTranscript(t *testing.T, home, absCwd, sessionId string, mtime time.Time) string {
	t.Helper()
	p := writeTranscriptAt(t, home, absCwd, sessionId, `{"type":"summary","summary":"a turn"}`+"\n")
	if err := os.Chtimes(p, mtime, mtime); err != nil {
		t.Fatal(err)
	}
	return p
}

// --- the derivation itself ---

// A present transcript's mtime IS the answer, and it beats the registry timestamp handed as the
// fallback: this is the whole point of the field's meaning (the last message, not the hook fire).
func TestDeriveLastActivityTranscriptMtimeWins(t *testing.T) {
	home := t.TempDir()
	touchTranscript(t, home, testAbsCwd, "sess-1", transcriptTs)

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(transcriptTs) {
		t.Fatalf("DeriveLastActivity = %v, want the transcript mtime %v (not the registry fallback)", got, transcriptTs)
	}
}

// The derived instant is normalised to UTC (the registry seeds UTC; the wire carries UTC), even
// though a stat's ModTime comes back in the local zone.
func TestDeriveLastActivityIsUTC(t *testing.T) {
	home := t.TempDir()
	touchTranscript(t, home, testAbsCwd, "sess-1", transcriptTs)

	if got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs); got.Location() != time.UTC {
		t.Fatalf("DeriveLastActivity location = %v, want UTC", got.Location())
	}
}

// An EMPTY sessionId is the standard state on the optimistic create path (D157: the row is persisted
// before the hook can report), not an error — it falls back to the registry timestamp.
func TestDeriveLastActivityEmptySessionIdFallsBack(t *testing.T) {
	got := DeriveLastActivity(t.TempDir(), "", testAbsCwd, registryTs)
	if !got.Equal(registryTs) {
		t.Fatalf("DeriveLastActivity(empty id) = %v, want the registry fallback %v", got, registryTs)
	}
}

// A transcript that does not exist falls back — never an error, never a panic.
func TestDeriveLastActivityMissingTranscriptFallsBack(t *testing.T) {
	got := DeriveLastActivity(t.TempDir(), "sess-1", testAbsCwd, registryTs)
	if !got.Equal(registryTs) {
		t.Fatalf("DeriveLastActivity(no transcript) = %v, want the registry fallback %v", got, registryTs)
	}
}

// A stat that FAILS for a reason other than "absent" also falls back. The failure is induced by
// planting a regular FILE where the encoded project DIR belongs, so stat-ing a path through it is
// ENOTDIR — deterministic regardless of the test uid (unlike a chmod, which root ignores).
func TestDeriveLastActivityStatErrorFallsBack(t *testing.T) {
	home := t.TempDir()
	projects := filepath.Join(home, ".claude", "projects")
	if err := os.MkdirAll(projects, 0o755); err != nil {
		t.Fatal(err)
	}
	// The encoded-cwd "dir" is a regular file => transcriptPath traverses through it => ENOTDIR.
	if err := os.WriteFile(filepath.Join(projects, encodeCwd(testAbsCwd)), []byte("not a dir"), 0o644); err != nil {
		t.Fatal(err)
	}

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(registryTs) {
		t.Fatalf("DeriveLastActivity(stat error) = %v, want the registry fallback %v", got, registryTs)
	}
}

// A transcript mtime OLDER than the registry timestamp is returned as-is: a resumed session whose
// hook just fired but whose last message predates it was genuinely last active at that message.
// There is no max()/monotonic clamp — the field means the last message.
func TestDeriveLastActivityOlderTranscriptIsNotClamped(t *testing.T) {
	home := t.TempDir()
	older := registryTs.Add(-3 * time.Hour)
	touchTranscript(t, home, testAbsCwd, "sess-1", older)

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(older) {
		t.Fatalf("DeriveLastActivity = %v, want the older transcript mtime %v (no clamp to the registry timestamp)", got, older)
	}
}

// --- the surfaces ---

// newActivityManager builds a manager whose PRODUCTION deriver is rooted at a temp home, and seeds
// the registry with two running sessions: "claude" (transcript key sess-a) and "claude-2" (sess-b),
// both stamped with the registry (hook-fire) timestamp. A test then plants transcripts under the
// returned home to drive the derivation.
func newActivityManager(t *testing.T) (*Manager, *fakeLauncher, string) {
	t.Helper()
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	home := t.TempDir()
	cfg.Home = home
	m.activity = newTranscriptActivity(cfg)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)
	return m, l, home
}

// findView returns the named view from a list response.
func findView(t *testing.T, resp contracts.SessionListResponse, name string) contracts.SessionView {
	t.Helper()
	for _, v := range resp.Sessions {
		if v.Name == name {
			return v
		}
	}
	t.Fatalf("view %q absent from %+v", name, resp.Sessions)
	return contracts.SessionView{}
}

// Surface 1/4 — the surface-③ list (→ the controller proxy → the bot's relative age) carries the
// derived value, and a session with no transcript keeps the registry fallback.
func TestListDerivesLastActivityFromTranscript(t *testing.T) {
	m, _, home := newActivityManager(t)
	touchTranscript(t, home, testAbsCwd, "sess-a", transcriptTs)

	resp := m.List()
	if got := findView(t, resp, "claude").LastActivityAt; !got.Equal(transcriptTs) {
		t.Errorf("List claude lastActivityAt = %v, want the transcript mtime %v", got, transcriptTs)
	}
	// claude-2 has no transcript => the registry timestamp is the fallback.
	if got := findView(t, resp, "claude-2").LastActivityAt; !got.Equal(registryTs) {
		t.Errorf("List claude-2 lastActivityAt = %v, want the registry fallback %v", got, registryTs)
	}
}

// Surface 2/4 — the localhost list (the picker + `kc session list`) carries the derived value.
func TestListLocalDerivesLastActivityFromTranscript(t *testing.T) {
	m, _, home := newActivityManager(t)
	touchTranscript(t, home, testAbsCwd, "sess-a", transcriptTs)

	resp := m.ListLocal()
	if got := findView(t, resp, "claude").LastActivityAt; !got.Equal(transcriptTs) {
		t.Errorf("ListLocal claude lastActivityAt = %v, want the transcript mtime %v", got, transcriptTs)
	}
	if got := findView(t, resp, "claude-2").LastActivityAt; !got.Equal(registryTs) {
		t.Errorf("ListLocal claude-2 lastActivityAt = %v, want the registry fallback %v", got, registryTs)
	}
}

// Surface 3/4 — the interactive status snapshot (`kc session status`) carries the derived value.
func TestStatusDerivesLastActivityFromTranscript(t *testing.T) {
	m, _, home := newActivityManager(t)
	touchTranscript(t, home, testAbsCwd, "sess-a", transcriptTs)

	snap, err := m.Status("claude")
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if !snap.LastActivityAt.Equal(transcriptTs) {
		t.Errorf("Status(claude).lastActivityAt = %v, want the transcript mtime %v", snap.LastActivityAt, transcriptTs)
	}

	snap2, err := m.Status("claude-2")
	if err != nil {
		t.Fatalf("Status(claude-2): %v", err)
	}
	if !snap2.LastActivityAt.Equal(registryTs) {
		t.Errorf("Status(claude-2).lastActivityAt = %v, want the registry fallback %v", snap2.LastActivityAt, registryTs)
	}
}

// The localhost list is ordered by what it DISPLAYS, not by the stored timestamp: claude-2's
// transcript is the most recent even though its registry timestamp is the OLDER of the two, so it
// sorts first. A sort left on the registry value would order [claude, claude-2] and fail here.
func TestListLocalSortsOnDerivedLastActivity(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	home := t.TempDir()
	cfg.Home = home
	m.activity = newTranscriptActivity(cfg)

	// claude: the NEWER registry timestamp, no transcript => derived = its registry timestamp.
	// claude-2: the OLDER registry timestamp, but the NEWEST transcript => derived = the mtime.
	registryNewer := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	registryOlder := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryNewer, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: testAbsCwd, LastActivityAt: registryOlder, Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	l.setAlive("claude-2", true)
	touchTranscript(t, home, testAbsCwd, "sess-b", transcriptTs) // 14:30 — newer than either registry stamp

	resp := m.ListLocal()
	if len(resp.Sessions) != 2 {
		t.Fatalf("ListLocal len = %d, want 2", len(resp.Sessions))
	}
	if resp.Sessions[0].Name != "claude-2" || resp.Sessions[1].Name != "claude" {
		t.Fatalf("order = [%s,%s], want [claude-2,claude] — the list must sort on the DERIVED lastActivityAt, not the registry timestamp",
			resp.Sessions[0].Name, resp.Sessions[1].Name)
	}
	if !resp.Sessions[0].LastActivityAt.Equal(transcriptTs) {
		t.Errorf("claude-2 lastActivityAt = %v, want the transcript mtime %v", resp.Sessions[0].LastActivityAt, transcriptTs)
	}
}

// reentrantActivity re-enters the manager during the derivation (trackedNames takes m.mu), so it
// proves the caller runs the derivation OFF the manager mutex — if the enrich still held m.mu, this
// re-entrant read would deadlock. It calls trackedNames rather than a view path because a view path
// would re-enter the derivation itself and recurse forever.
type reentrantActivity struct {
	m *Manager
}

func (r *reentrantActivity) LastActivity(sessionId, cwd string, fallback time.Time) time.Time {
	r.m.trackedNames() // re-enter the manager; deadlocks if the caller still holds m.mu
	return transcriptTs
}

// WK-08 (the documented invariant this task must not regress): the transcript I/O behind
// lastActivityAt runs off m.mu on ALL THREE manager surfaces — including List and Status, which used
// to compute and return entirely inside the critical section. A structural guard, not a timing one:
// a derivation under the lock hangs the re-entrant read forever.
func TestLastActivityDerivedOffTheManagerMutex(t *testing.T) {
	for _, tc := range []struct {
		name  string
		drive func(*Manager)
	}{
		{"List", func(m *Manager) { m.List() }},
		{"ListLocal", func(m *Manager) { m.ListLocal() }},
		{"Status", func(m *Manager) { _, _ = m.Status("claude") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			l := newFakeLauncher()
			m, _, _ := newManager(t, l)
			m.activity = &reentrantActivity{m: m}
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
				{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
			}})
			l.setAlive("claude", true)

			done := make(chan struct{})
			go func() { defer close(done); tc.drive(m) }()
			select {
			case <-done:
			case <-time.After(2 * time.Second):
				t.Fatalf("%s deadlocked — the lastActivityAt derivation must run OFF the manager mutex (WK-08)", tc.name)
			}
		})
	}
}

// The production manager wires the transcript deriver by default (NewManager), so every surface gets
// the derivation without a caller opting in — the field cannot mean one thing on one surface and
// something else on another.
func TestNewManagerWiresTranscriptActivity(t *testing.T) {
	useStateDir(t, t.TempDir())
	m := NewManager(&config.Config{Home: "/home/agent"}, newFakeLauncher(), NewReportHolder())
	a, ok := m.activity.(*transcriptActivity)
	if !ok {
		t.Fatalf("NewManager activity = %T, want *transcriptActivity", m.activity)
	}
	if a.home != "/home/agent" {
		t.Errorf("deriver home = %q, want the config's Home", a.home)
	}
}
