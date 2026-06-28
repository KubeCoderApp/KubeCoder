package capability

import (
	"encoding/json"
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
