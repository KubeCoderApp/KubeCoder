package session

import (
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// useClaudeHome points cfg.Home at a t.TempDir() carrying Claude's status directory and returns that
// directory, so a test writes real status files and the production reader parses them (no seam, no
// real ~/.claude).
func useClaudeHome(t *testing.T, cfg *config.Config) string {
	t.Helper()
	home := t.TempDir()
	cfg.Home = home
	dir := filepath.Join(home, ".claude", claudeStatusSubdir)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir status dir: %v", err)
	}
	return dir
}

// writeStatusFile writes one status file verbatim, so a test can express the exact JSON shapes seen
// live (including the ones missing fields) rather than only what a Go struct can marshal.
func writeStatusFile(t *testing.T, dir, name, body string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o644); err != nil {
		t.Fatalf("write %s: %v", name, err)
	}
}

// warnings returns every WARN-level record captured — the level the miss logs use, so a degradation
// that stopped announcing itself fails the test.
func (h *recordingHandler) warnings() []slog.Record {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]slog.Record, 0, len(h.records))
	for _, r := range h.records {
		if r.Level == slog.LevelWarn {
			out = append(out, r)
		}
	}
	return out
}

// The allowlist is exactly {busy, shell}: idle, waiting (a turn parked on the operator) and any
// value a future `claude` introduces all read as not working.
func TestClaudeActivityAllowlist(t *testing.T) {
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-busy","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-shell","status":"shell"}`)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-idle","status":"idle"}`)
	writeStatusFile(t, dir, "14.json", `{"sessionId":"sess-waiting","status":"waiting","waitingFor":"input needed"}`)
	writeStatusFile(t, dir, "15.json", `{"sessionId":"sess-future","status":"compacting"}`)

	activity := readClaudeActivity(cfg.Home)
	for id, want := range map[string]bool{
		"sess-busy":    true,
		"sess-shell":   true,
		"sess-idle":    false,
		"sess-waiting": false,
		"sess-future":  false,
	} {
		if got := activity.interrupted("claude", id); got != want {
			t.Errorf("interrupted(%q) = %v, want %v", id, got, want)
		}
	}
}

// Every broken shape degrades to "not interrupted" and says so in the log: an absent directory, an
// unreadable file, unparseable JSON, a file with no sessionId, and the live shape that carries no
// status field at all.
func TestClaudeActivityDegradesOnEveryBrokenShape(t *testing.T) {
	t.Run("no directory", func(t *testing.T) {
		h := captureLogs(t)
		activity := readClaudeActivity(filepath.Join(t.TempDir(), "nothing-here"))
		if activity.interrupted("claude", "sess-1") {
			t.Error("a missing status directory must read as not interrupted")
		}
		if len(h.warnings()) == 0 {
			t.Error("a missing status directory must be logged loudly")
		}
	})

	t.Run("broken files", func(t *testing.T) {
		cfg := &config.Config{}
		dir := useClaudeHome(t, cfg)
		// A dangling symlink is the unreadable case: it survives the directory listing but fails the read.
		if err := os.Symlink(filepath.Join(dir, "gone"), filepath.Join(dir, "21.json")); err != nil {
			t.Fatalf("symlink: %v", err)
		}
		writeStatusFile(t, dir, "22.json", `{"sessionId":"sess-torn","status":"bu`)
		writeStatusFile(t, dir, "23.json", `{"cwd":"/work","kind":"interactive","status":"busy"}`)
		// The shape live in this env today: a valid file with no status field (a subagent process).
		writeStatusFile(t, dir, "24.json",
			`{"pid":7,"sessionId":"sess-nostatus","cwd":"/work","kind":"interactive","entrypoint":"sdk-cli","agent":"plan-reviewer"}`)
		writeStatusFile(t, dir, "notes.txt", `{"sessionId":"sess-txt","status":"busy"}`)

		h := captureLogs(t)
		activity := readClaudeActivity(cfg.Home)
		for _, id := range []string{"sess-torn", "sess-nostatus", "sess-txt", "sess-absent"} {
			if activity.interrupted("claude", id) {
				t.Errorf("%q must read as not interrupted", id)
			}
		}
		// One warning per broken file (dangling symlink, torn JSON, no sessionId, no status) plus one
		// per row asked about above; a non-.json file is skipped silently.
		if got := len(h.warnings()); got != 8 {
			t.Errorf("warnings = %d, want 8 (four broken files + four unresolvable rows)", got)
		}
	})

	t.Run("row with no sessionId", func(t *testing.T) {
		cfg := &config.Config{}
		dir := useClaudeHome(t, cfg)
		writeStatusFile(t, dir, "31.json", `{"sessionId":"sess-1","status":"busy"}`)

		h := captureLogs(t)
		if readClaudeActivity(cfg.Home).interrupted("claude", "") {
			t.Error("a row with no recorded sessionId must read as not interrupted")
		}
		if len(h.warnings()) != 1 {
			t.Errorf("warnings = %d, want 1 (the id-less row)", len(h.warnings()))
		}
	})
}

// Two files can carry the SAME sessionId — a pod's live file plus an earlier pod's leftover — and the
// directory says nothing about which is current, so any file claiming work wins.
func TestClaudeActivityDuplicateSessionIdPrefersWorking(t *testing.T) {
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "41.json", `{"sessionId":"sess-1","status":"idle"}`)
	writeStatusFile(t, dir, "42.json", `{"sessionId":"sess-1","status":"busy"}`)
	writeStatusFile(t, dir, "43.json", `{"sessionId":"sess-2","status":"busy"}`)
	writeStatusFile(t, dir, "44.json", `{"sessionId":"sess-2","status":"idle"}`)

	activity := readClaudeActivity(cfg.Home)
	if !activity.interrupted("claude", "sess-1") || !activity.interrupted("claude-2", "sess-2") {
		t.Error("a session with any file claiming work must read as interrupted, whatever the file order")
	}
}

// The pid in the filename is never a key: ~/.claude is the shared home, so a foreign pod's file for a
// DIFFERENT session id must not answer for this pod's row even when the filenames collide.
func TestClaudeActivityMatchesOnSessionIdNotFilename(t *testing.T) {
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "51.json", `{"pid":51,"sessionId":"other-pods-session","status":"busy"}`)

	activity := readClaudeActivity(cfg.Home)
	if activity.interrupted("claude", "sess-1") {
		t.Error("a foreign session's status file must not answer for this row")
	}
	if !activity.interrupted("claude", "other-pods-session") {
		t.Error("the id inside the file is the key")
	}
}
