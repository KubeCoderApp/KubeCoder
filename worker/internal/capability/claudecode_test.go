package capability

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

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

func writeRecord(t *testing.T, workRoot string, rec map[string]any) {
	t.Helper()
	p := session.RecordPath(workRoot)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	data, _ := json.Marshal(rec)
	if err := os.WriteFile(p, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestStatusStoppedWhenNoTmux(t *testing.T) {
	workRoot := t.TempDir()
	withTmuxAlive(t, false)
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot})
	st := NewClaudeCode(cfg).Status()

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
		t.Errorf("sessionId/resumedFrom should be nil without a record")
	}
}

func TestStatusRunningWithRecord(t *testing.T) {
	workRoot := t.TempDir()
	withTmuxAlive(t, true)
	writeRecord(t, workRoot, map[string]any{
		"sessionId":      "sess-1",
		"resumedFrom":    "sess-0",
		"lastActivityAt": "2026-06-19T12:00:00Z",
	})
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: workRoot})
	st := NewClaudeCode(cfg).Status()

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
	if st.ResumedFrom == nil || *st.ResumedFrom != "sess-0" {
		t.Errorf("resumedFrom = %v, want sess-0", st.ResumedFrom)
	}
	if st.LastActivityAt == nil {
		t.Errorf("lastActivityAt should be parsed")
	}
}
