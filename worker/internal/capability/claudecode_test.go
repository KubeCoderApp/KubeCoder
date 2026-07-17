package capability

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// withTmuxAlive temporarily replaces the tmux liveness seam.
func withTmuxAlive(t *testing.T, alive bool) {
	t.Helper()
	orig := session.TmuxSessionAlive
	session.TmuxSessionAlive = func(string) bool { return alive }
	t.Cleanup(func() { session.TmuxSessionAlive = orig })
}

func bootRegistry(id string, ts time.Time) contracts.RuntimeState {
	return contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: session.TmuxSession, SessionId: id, Cwd: "proj", LastActivityAt: ts, Status: contracts.SessionRegistryStatusRunning},
	}}
}

func TestStatusStoppedWhenNoBootEntry(t *testing.T) { // TS-07-02 (no entry)
	internaltest.UseStateDir(t, t.TempDir())
	withTmuxAlive(t, false)
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if !st.Enabled {
		t.Errorf("enabled = false, want true (hardcoded)")
	}
	if st.SessionState != "stopped" {
		t.Errorf("sessionState = %q, want stopped", st.SessionState)
	}
	if st.TmuxSession != nil {
		t.Errorf("tmuxSession = %v, want nil", st.TmuxSession)
	}
	if st.SessionId != nil || st.ResumedFrom != nil {
		t.Errorf("sessionId/resumedFrom should be nil without an entry")
	}
}

func TestStatusStoppedWhenBootEntryButTmuxDead(t *testing.T) { // TS-07-02
	withTmuxAlive(t, false)
	internaltest.SeedRegistry(t, t.TempDir(), bootRegistry("sess-1", time.Now().UTC()))
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if st.SessionState != "stopped" {
		t.Errorf("sessionState = %q, want stopped (derived from live tmux)", st.SessionState)
	}
	if st.TmuxSession != nil {
		t.Errorf("tmuxSession = %v, want nil when tmux dead", st.TmuxSession)
	}
	// the representative id still surfaces from the registry entry
	if st.SessionId == nil || *st.SessionId != "sess-1" {
		t.Errorf("sessionId = %v, want sess-1", st.SessionId)
	}
}

func TestStatusRunningFromBootEntry(t *testing.T) { // TS-07-01
	withTmuxAlive(t, true)
	ts := time.Date(2026, 6, 19, 12, 0, 0, 0, time.UTC)
	internaltest.SeedRegistry(t, t.TempDir(), bootRegistry("sess-1", ts))
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if !st.Enabled {
		t.Errorf("enabled = false, want true")
	}
	if st.SessionState != "running" {
		t.Errorf("sessionState = %q, want running", st.SessionState)
	}
	if st.TmuxSession == nil || *st.TmuxSession != "claude" {
		t.Errorf("tmuxSession = %v, want claude", st.TmuxSession)
	}
	if st.SessionId == nil || *st.SessionId != "sess-1" {
		t.Errorf("sessionId = %v, want sess-1", st.SessionId)
	}
	if st.LastActivityAt == nil || !st.LastActivityAt.Equal(ts) {
		t.Errorf("lastActivityAt = %v, want %v", st.LastActivityAt, ts)
	}
}

// bootTranscriptCwd is the boot session's absolute recorded cwd; bootProjectDir is Claude's encoded
// project dir for it (D041), spelled out here INDEPENDENTLY of session.encodeCwd — deriving the
// fixture path from the code under test would make the assertion tautological.
const (
	bootTranscriptCwd = "/work/proj"
	bootProjectDir    = "-work-proj"
)

// writeBootTranscript plants the boot session's transcript at its D041 path with body, and forces
// the file's mtime to mtime — a real file with a real mtime (the filesystem is a controlled
// component). The mtime is deliberately set to a WRONG answer in every caller below, so this
// surface's assertions cannot pass on a derivation that reads the file instead of its records.
func writeBootTranscript(t *testing.T, home, body string, mtime time.Time) {
	t.Helper()
	p := filepath.Join(home, ".claude", "projects", bootProjectDir, "sess-1.jsonl")
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(p, mtime, mtime); err != nil {
		t.Fatal(err)
	}
}

// messageRecord renders a real assistant message record carrying a `timestamp` — the shape Claude
// actually writes. (The old fixture here used `{"type":"summary"}`, a shape that occurs 0 times
// across the 5,939 live transcripts and carries no timestamp at all.)
func messageRecord(ts time.Time, text string) string {
	return `{"type":"assistant","timestamp":"` + ts.UTC().Format("2006-01-02T15:04:05.000Z") +
		`","message":{"role":"assistant","content":[{"type":"text","text":"` + text + `"}]}}` + "\n"
}

// seedBootSession seeds the registry with the boot session stamped at the hook-fire timestamp (the
// fallback) and returns a temp home for its transcript.
func seedBootSession(t *testing.T, registryTs time.Time) string {
	t.Helper()
	internaltest.SeedRegistry(t, t.TempDir(), contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: session.TmuxSession, SessionId: "sess-1", Cwd: bootTranscriptCwd, LastActivityAt: registryTs,
			Status: contracts.SessionRegistryStatusRunning},
	}})
	return t.TempDir()
}

// Surface 4/4 — /status.claudeCode.lastActivityAt is the instant of the boot session's last MESSAGE
// RECORD, not the registry's stored hook-fire timestamp it falls back to, and not the file's mtime.
func TestStatusLastActivityFromTranscriptMessage(t *testing.T) {
	withTmuxAlive(t, true)
	registryTs := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	transcriptTs := time.Date(2026, 6, 19, 14, 30, 0, 0, time.UTC)
	home := seedBootSession(t, registryTs)
	// The message landed at 14:30; the file's mtime is a much later decoy.
	writeBootTranscript(t, home, messageRecord(transcriptTs, "a turn"), transcriptTs.Add(3*time.Hour))

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if st.LastActivityAt == nil {
		t.Fatal("lastActivityAt = nil, want the last message's instant")
	}
	if !st.LastActivityAt.Equal(transcriptTs) {
		t.Errorf("lastActivityAt = %v, want the last message's instant %v (not the registry timestamp %v, "+
			"and not the file's mtime)", *st.LastActivityAt, transcriptTs, registryTs)
	}
}

// The reported symptom at surface 4/4: this capability reads the registry directly (no manager, no
// lock) and calls the shared session.DeriveLastActivity, so it must be pinned to the last message
// across a resume exactly like the three manager surfaces are. A deploy resumes every session.
func TestStatusLastActivityDoesNotMoveOnAResume(t *testing.T) {
	withTmuxAlive(t, true)
	registryTs := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	pongTs := time.Date(2026, 7, 17, 5, 25, 19, 716000000, time.UTC)
	resumeTs := time.Date(2026, 7, 17, 5, 26, 17, 394000000, time.UTC)
	home := seedBootSession(t, registryTs)
	// The live shape: a real turn, then Claude's resume bookkeeping, then the bumped mtime.
	body := messageRecord(pongTs, "pong") +
		`{"type":"bridge-session","sessionId":"740f95d9","bridgeSessionId":"cse_01Dy","lastSequenceNum":0}` + "\n"
	writeBootTranscript(t, home, body, resumeTs)

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if st.LastActivityAt == nil {
		t.Fatal("lastActivityAt = nil, want the message's instant")
	}
	if !st.LastActivityAt.Equal(pongTs) {
		t.Errorf("lastActivityAt = %v, want the message's instant %v — a resume appends only bookkeeping "+
			"and must not move the field, though it bumps the mtime to %v", *st.LastActivityAt, pongTs, resumeTs)
	}
}

// A transcript holding no timestamped record (reachable: 73% of live transcripts exceed the read
// window, and a window can hold only bookkeeping) falls back to the registry's stored timestamp —
// and the pointer guard still applies to the DERIVED value.
func TestStatusLastActivityNoTimestampedRecordFallsBack(t *testing.T) {
	withTmuxAlive(t, true)
	registryTs := time.Date(2026, 6, 19, 10, 0, 0, 0, time.UTC)
	home := seedBootSession(t, registryTs)
	writeBootTranscript(t, home, `{"type":"bridge-session","sessionId":"740f95d9"}`+"\n", time.Date(2026, 6, 19, 14, 30, 0, 0, time.UTC))

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if st.LastActivityAt == nil {
		t.Fatal("lastActivityAt = nil, want the registry fallback")
	}
	if !st.LastActivityAt.Equal(registryTs) {
		t.Errorf("lastActivityAt = %v, want the registry fallback %v", *st.LastActivityAt, registryTs)
	}
}

func TestStatusResumedFromHolder(t *testing.T) { // TS-07-01 (resumedFrom)
	withTmuxAlive(t, true)
	internaltest.SeedRegistry(t, t.TempDir(), bootRegistry("sess-1", time.Now().UTC()))
	holder := session.NewReportHolder()
	internaltest.StageReport(holder, session.TmuxSession, session.Report{
		SessionId:   "sess-1",
		ResumedFrom: "sess-0",
		Source:      "resume",
	})
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	st := NewClaudeCode(cfg, holder).Status()

	if st.ResumedFrom == nil || *st.ResumedFrom != "sess-0" {
		t.Errorf("resumedFrom = %v, want sess-0 (from the boot session's report holder)", st.ResumedFrom)
	}
}

func TestStatusZeroValueGuardOmitsFields(t *testing.T) { // TS-07-02 (zero-value guard)
	withTmuxAlive(t, true)
	// A hand-built boot entry with a ZERO lastActivityAt + EMPTY sessionId and NO report.
	internaltest.SeedRegistry(t, t.TempDir(), contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: session.TmuxSession, Cwd: "proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	st := NewClaudeCode(cfg, session.NewReportHolder()).Status()

	if st.LastActivityAt != nil {
		t.Errorf("lastActivityAt = %v, want nil (zero instant must not surface)", st.LastActivityAt)
	}
	if st.SessionId != nil {
		t.Errorf("sessionId = %v, want nil (empty id must not surface)", st.SessionId)
	}
	if st.ResumedFrom != nil {
		t.Errorf("resumedFrom = %v, want nil", st.ResumedFrom)
	}

	// And none of those fields appear in the marshalled JSON (no 0001-01-01, no empty id).
	raw, err := json.Marshal(st)
	if err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"lastActivityAt", "sessionId", "resumedFrom", "0001-01-01"} {
		if strings.Contains(string(raw), field) {
			t.Errorf("marshalled status %q must omit %q", raw, field)
		}
	}
}
