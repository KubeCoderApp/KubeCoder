package session

import (
	"os"
	"path/filepath"
	"strings"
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

// mtimeDecoyOffset is how far a fixture's FILE MTIME is pushed past the instant of the message
// inside it. Every fixture below is built this way on purpose: the file's mtime is a WRONG answer
// that no assertion accepts, so a derivation that ever went back to reading the mtime fails this
// suite instead of passing it. Task 01's fixtures could not catch the shipped defect precisely
// because their mtime and their content agreed (worker/docs/testing.md).
const mtimeDecoyOffset = 3 * time.Hour

// messageRecord renders a REAL conversation message record: an assistant turn carrying a
// `timestamp`, in the exact wire shape Claude writes (RFC3339, milliseconds, always Z — the one
// layout every timestamp in every live transcript uses; see lastactivity.go for the census).
func messageRecord(ts time.Time, text string) string {
	return `{"type":"assistant","timestamp":"` + ts.UTC().Format("2006-01-02T15:04:05.000Z") +
		`","message":{"role":"assistant","content":[{"type":"text","text":` + mustJSONString(text) + `}]}}` + "\n"
}

// bookkeepingRecord renders one of Claude's UNTIMESTAMPED bookkeeping records — the writes that
// bump the transcript's mtime without a message behind them. `bridge-session` is the one the live
// findings caught (handovers/087_live_findings.md §3); the census found 10 such types in the session
// transcripts the worker reads, and NONE of them carries a `timestamp`, which is exactly what the
// derivation keys on.
func bookkeepingRecord(recType string) string {
	return `{"type":"` + recType + `","sessionId":"740f95d9-c2ef-49bc-8788-5ae73de7dda5"}` + "\n"
}

// writeTranscriptWithMtime writes body as sessionId's transcript and forces the file's mtime to
// mtime — a REAL file with a REAL mtime under t.TempDir() (the filesystem is a controlled
// component, worker/docs/testing.md).
func writeTranscriptWithMtime(t *testing.T, home, absCwd, sessionId, body string, mtime time.Time) string {
	t.Helper()
	p := writeTranscriptAt(t, home, absCwd, sessionId, body)
	if err := os.Chtimes(p, mtime, mtime); err != nil {
		t.Fatal(err)
	}
	return p
}

// touchTranscript writes a transcript whose one REAL MESSAGE landed at msgAt, and deliberately
// stamps the FILE with a much later mtime (the decoy). msgAt is the only correct answer; the mtime
// is the answer the shipped bug gave.
func touchTranscript(t *testing.T, home, absCwd, sessionId string, msgAt time.Time) string {
	t.Helper()
	return writeTranscriptWithMtime(t, home, absCwd, sessionId, messageRecord(msgAt, "a turn"), msgAt.Add(mtimeDecoyOffset))
}

// resumedTranscript reproduces the LIVE DEFECT (handovers/087_live_findings.md §3): a real message
// at msgAt, then Claude's own resume bookkeeping appended AFTER it, which advances the file's mtime
// to resumedAt with no new message. This is the fixture the mtime derivation could not survive.
func resumedTranscript(t *testing.T, home, sessionId string, msgAt, resumedAt time.Time, bookkeeping ...string) {
	t.Helper()
	body := messageRecord(msgAt, "pong")
	for _, b := range bookkeeping {
		body += bookkeepingRecord(b)
	}
	writeTranscriptWithMtime(t, home, testAbsCwd, sessionId, body, resumedAt)
}

// --- the derivation itself ---

// The instants of the live defect (handovers/087_live_findings.md §3), to the millisecond Claude
// actually records: the real "pong" turn, and the resume 58s later that bumped the file's mtime
// with no new message.
var (
	pongTs   = time.Date(2026, 7, 17, 5, 25, 19, 716000000, time.UTC)
	resumeTs = time.Date(2026, 7, 17, 5, 26, 17, 394000000, time.UTC)
)

// THE REPORTED SYMPTOM, reproduced (the load-bearing test). A resume with NO new message must not
// move lastActivityAt: the transcript holds the real "pong" turn at 05:25:19.716, then Claude's own
// `bridge-session` bookkeeping appended after it, and the file's mtime is the resume instant 58s
// later. The derivation must report the MESSAGE's instant, not the file's.
//
// This is the exact live sequence that failed against prd, twice. It fails against an mtime
// derivation by construction.
func TestDeriveLastActivityResumeWithNoNewMessageDoesNotMove(t *testing.T) {
	home := t.TempDir()
	resumedTranscript(t, home, "sess-1", pongTs, resumeTs, "ai-title", "bridge-session")

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(pongTs) {
		t.Fatalf("DeriveLastActivity = %v, want the real message's instant %v — a resume that appends only "+
			"bookkeeping (no new message) must NOT move lastActivityAt, even though it bumps the file's mtime to %v",
			got, pongTs, resumeTs)
	}
}

// The fix is not a `bridge-session` special case. EVERY untimestamped bookkeeping type the census
// found trailing a real transcript must leave the field pinned to the message — that is what makes
// the discriminator ("does the record carry a timestamp?") rather than a list of type names the
// thing under test, and what keeps the next Claude Code release from re-opening the bug.
func TestDeriveLastActivityBookkeepingTypesDoNotMoveIt(t *testing.T) {
	// The trailing types the census measured across 400 sampled live session transcripts — the
	// untimestamped line ~92% of them end on.
	for _, recType := range []string{"last-prompt", "bridge-session", "mode", "ai-title", "permission-mode", "agent-setting"} {
		t.Run(recType, func(t *testing.T) {
			home := t.TempDir()
			resumedTranscript(t, home, "sess-1", pongTs, resumeTs, recType)

			got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
			if !got.Equal(pongTs) {
				t.Fatalf("DeriveLastActivity with a trailing %q record = %v, want the message's instant %v "+
					"(an untimestamped bookkeeping record must never move the field)", recType, got, pongTs)
			}
		})
	}
}

// The last MESSAGE RECORD's instant IS the answer, and it beats both wrong signals at once: the
// registry timestamp handed as the fallback, and the file's own (much later) mtime.
func TestDeriveLastActivityLastMessageRecordWins(t *testing.T) {
	home := t.TempDir()
	touchTranscript(t, home, testAbsCwd, "sess-1", transcriptTs)

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(transcriptTs) {
		t.Fatalf("DeriveLastActivity = %v, want the message record's instant %v (not the registry fallback %v, "+
			"and not the file's mtime %v)", got, transcriptTs, registryTs, transcriptTs.Add(mtimeDecoyOffset))
	}
}

// The derived instant is normalised to UTC (the registry seeds UTC; the wire carries UTC).
func TestDeriveLastActivityIsUTC(t *testing.T) {
	home := t.TempDir()
	touchTranscript(t, home, testAbsCwd, "sess-1", transcriptTs)

	if got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs); got.Location() != time.UTC {
		t.Fatalf("DeriveLastActivity location = %v, want UTC", got.Location())
	}
}

// The live PASS that must not regress: a session left idle does not move. Re-reading an unchanged
// transcript reports the same instant, not a creeping one.
func TestDeriveLastActivityIdleDoesNotMove(t *testing.T) {
	home := t.TempDir()
	touchTranscript(t, home, testAbsCwd, "sess-1", transcriptTs)

	first := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	second := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !first.Equal(second) || !first.Equal(transcriptTs) {
		t.Fatalf("idle re-read = %v then %v, want a stable %v", first, second, transcriptTs)
	}
}

// The other live PASS that must not regress: a REAL new message advances the field to that message.
// The bookkeeping already in the file (a resume's leftovers) does not hold it back.
func TestDeriveLastActivityAdvancesWithANewMessage(t *testing.T) {
	home := t.TempDir()
	resumedTranscript(t, home, "sess-1", pongTs, resumeTs, "bridge-session")
	if got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs); !got.Equal(pongTs) {
		t.Fatalf("precondition: DeriveLastActivity = %v, want %v", got, pongTs)
	}

	// A real turn lands after the resume: the field must follow it.
	newTurn := resumeTs.Add(2 * time.Minute)
	body := messageRecord(pongTs, "pong") + bookkeepingRecord("bridge-session") + messageRecord(newTurn, "a fresh answer")
	writeTranscriptWithMtime(t, home, testAbsCwd, "sess-1", body, newTurn.Add(mtimeDecoyOffset))

	if got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs); !got.Equal(newTurn) {
		t.Fatalf("DeriveLastActivity after a new message = %v, want the new message's instant %v", got, newTurn)
	}
}

// Records are NOT ordered by timestamp on disk (328/386 sampled live transcripts have a
// non-monotonic sequence; in 4 the final timestamped record is not the newest). The derivation
// takes the NEWEST timestamp in the window, so an out-of-order trailing record cannot drag the
// field backwards.
func TestDeriveLastActivityTakesNewestNotLastRecord(t *testing.T) {
	home := t.TempDir()
	older := transcriptTs.Add(-5 * time.Minute)
	// The NEWEST message is written BEFORE an older one — the out-of-order shape live files show.
	body := messageRecord(transcriptTs, "the newest turn") + messageRecord(older, "an out-of-order straggler")
	writeTranscriptWithMtime(t, home, testAbsCwd, "sess-1", body, transcriptTs.Add(mtimeDecoyOffset))

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(transcriptTs) {
		t.Fatalf("DeriveLastActivity = %v, want the NEWEST timestamp %v, not the last record's %v", got, transcriptTs, older)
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

// An open that FAILS for a reason other than "absent" also falls back. The failure is induced by
// planting a regular FILE where the encoded project DIR belongs, so opening a path through it is
// ENOTDIR — deterministic regardless of the test uid (unlike a chmod, which root ignores).
func TestDeriveLastActivityOpenErrorFallsBack(t *testing.T) {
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
		t.Fatalf("DeriveLastActivity(open error) = %v, want the registry fallback %v", got, registryTs)
	}
}

// A transcript whose read window holds NO timestamped record falls back. This is a REAL, reachable
// case, not a theoretical one: 73% of live transcripts exceed the 128 KB window, and 1 of 80 sampled
// large files had a window holding only bookkeeping (one giant preceding record ate the rest). It
// must be a normal fallback — no error, no panic, and no 0001-01-01 zero instant.
func TestDeriveLastActivityNoTimestampedRecordInWindowFallsBack(t *testing.T) {
	home := t.TempDir()
	// Bookkeeping only — exactly what that live window contained.
	body := bookkeepingRecord("bridge-session") + bookkeepingRecord("last-prompt") +
		bookkeepingRecord("mode") + bookkeepingRecord("permission-mode")
	writeTranscriptWithMtime(t, home, testAbsCwd, "sess-1", body, transcriptTs)

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(registryTs) {
		t.Fatalf("DeriveLastActivity(no timestamped record) = %v, want the registry fallback %v", got, registryTs)
	}
}

// The real-transcript shape the summarizer's window is sized for: a message sits within the tail
// window of a file far larger than it, behind megabytes of preceding records. The bounded read must
// still find it (and must not be defeated by the partial leading line it drops).
func TestDeriveLastActivityLargeTranscriptFindsMessageInWindow(t *testing.T) {
	home := t.TempDir()
	var b strings.Builder
	filler := messageRecord(registryTs.Add(-24*time.Hour), "an ancient filler turn")
	for b.Len() < 2*summaryTailBytes {
		b.WriteString(filler)
	}
	b.WriteString(messageRecord(transcriptTs, "the newest turn"))
	b.WriteString(bookkeepingRecord("bridge-session")) // the ~92% case: the file ends on bookkeeping
	writeTranscriptWithMtime(t, home, testAbsCwd, "sess-1", b.String(), transcriptTs.Add(mtimeDecoyOffset))

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(transcriptTs) {
		t.Fatalf("DeriveLastActivity(large transcript) = %v, want the newest in-window message %v", got, transcriptTs)
	}
}

// A last message OLDER than the registry timestamp is returned as-is: a resumed session whose hook
// just fired but whose last message predates it was genuinely last active at that message. There is
// no max()/monotonic clamp — the field means the last message. Ported onto a RECORD fixture: task
// 01's version hand-set an old mtime, which is precisely the state a real resume destroys, so it
// proved nothing about the real thing.
func TestDeriveLastActivityOlderMessageIsNotClamped(t *testing.T) {
	home := t.TempDir()
	older := registryTs.Add(-3 * time.Hour)
	// The message predates the hook fire; the resume's bookkeeping trails it and pushes the file's
	// mtime PAST the fallback — the exact live state.
	resumedTranscript(t, home, "sess-1", older, registryTs.Add(time.Minute), "bridge-session")

	got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
	if !got.Equal(older) {
		t.Fatalf("DeriveLastActivity = %v, want the older message's instant %v (no clamp to the registry timestamp)", got, older)
	}
}

// The forgiving contract is the point: malformed, truncated and empty input never panics and never
// errors — each case either finds the last good message or falls back.
func TestDeriveLastActivityMalformedInputNeverPanics(t *testing.T) {
	for _, tc := range []struct {
		name string
		body string
		want time.Time
	}{
		{
			// The concurrent-append case: Claude is mid-write while the worker reads.
			name: "truncated trailing record",
			body: messageRecord(transcriptTs, "a turn") + `{"type":"assistant","timestamp":"2026-06-19T15`,
			want: transcriptTs,
		},
		{
			name: "garbage line after a real message",
			body: messageRecord(transcriptTs, "a turn") + "not json at all\n",
			want: transcriptTs,
		},
		{
			name: "empty file",
			body: "",
			want: registryTs,
		},
		{
			name: "unparseable timestamp",
			body: `{"type":"assistant","timestamp":"not-a-timestamp","message":{"role":"assistant","content":"x"}}` + "\n",
			want: registryTs,
		},
		{
			// A JSON value that is not an object at all — the projection must not choke on it.
			name: "non-object json line",
			body: "[1,2,3]\n" + messageRecord(transcriptTs, "a turn"),
			want: transcriptTs,
		},
		{
			name: "timestamp of the wrong json type",
			body: `{"type":"assistant","timestamp":12345}` + "\n",
			want: registryTs,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			writeTranscriptWithMtime(t, home, testAbsCwd, "sess-1", tc.body, transcriptTs.Add(mtimeDecoyOffset))

			got := DeriveLastActivity(home, "sess-1", testAbsCwd, registryTs)
			if !got.Equal(tc.want) {
				t.Fatalf("DeriveLastActivity(%s) = %v, want %v", tc.name, got, tc.want)
			}
		})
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
		t.Errorf("List claude lastActivityAt = %v, want the last message's instant %v", got, transcriptTs)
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
		t.Errorf("ListLocal claude lastActivityAt = %v, want the last message's instant %v", got, transcriptTs)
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
		t.Errorf("Status(claude).lastActivityAt = %v, want the last message's instant %v", snap.LastActivityAt, transcriptTs)
	}

	snap2, err := m.Status("claude-2")
	if err != nil {
		t.Fatalf("Status(claude-2): %v", err)
	}
	if !snap2.LastActivityAt.Equal(registryTs) {
		t.Errorf("Status(claude-2).lastActivityAt = %v, want the registry fallback %v", snap2.LastActivityAt, registryTs)
	}
}

// The reported symptom at the SURFACE, not just in the derivation: a resumed session (bookkeeping
// appended, mtime bumped, no new message) reports its last MESSAGE on every surface an operator
// reads. This is what "after a deploy, every session claims it was just active" looked like.
func TestSurfacesDoNotMoveOnAResumeWithNoNewMessage(t *testing.T) {
	m, _, home := newActivityManager(t)
	resumedTranscript(t, home, "sess-a", pongTs, resumeTs, "ai-title", "bridge-session")

	if got := findView(t, m.List(), "claude").LastActivityAt; !got.Equal(pongTs) {
		t.Errorf("List claude lastActivityAt = %v, want the message's instant %v (a resume must not move it)", got, pongTs)
	}
	if got := findView(t, m.ListLocal(), "claude").LastActivityAt; !got.Equal(pongTs) {
		t.Errorf("ListLocal claude lastActivityAt = %v, want the message's instant %v (a resume must not move it)", got, pongTs)
	}
	snap, err := m.Status("claude")
	if err != nil {
		t.Fatalf("Status(claude): %v", err)
	}
	if !snap.LastActivityAt.Equal(pongTs) {
		t.Errorf("Status(claude).lastActivityAt = %v, want the message's instant %v (a resume must not move it)", snap.LastActivityAt, pongTs)
	}
}

// The localhost list is ordered by what it DISPLAYS, not by the stored timestamp: claude-2's last
// message is the most recent even though its registry timestamp is the OLDER of the two, so it
// sorts first. A sort left on the registry value would order [claude, claude-2] and fail here.
func TestListLocalSortsOnDerivedLastActivity(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	home := t.TempDir()
	cfg.Home = home
	m.activity = newTranscriptActivity(cfg)

	// claude: the NEWER registry timestamp, no transcript => derived = its registry timestamp.
	// claude-2: the OLDER registry timestamp, but the NEWEST message => derived = that message.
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
		t.Errorf("claude-2 lastActivityAt = %v, want the last message's instant %v", resp.Sessions[0].LastActivityAt, transcriptTs)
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
// a derivation under the lock hangs the re-entrant read forever. The derivation is now a bounded
// RECORD READ rather than a stat, which makes holding the lock across it a worse regression than it
// already was — so this guard matters more, not less.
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
