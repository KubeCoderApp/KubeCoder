package session

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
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
		if got := activity.evidence("claude", id).working; got != want {
			t.Errorf("wasWorking(%q) = %v, want %v", id, got, want)
		}
	}
}

// Only busy is mid-turn: a finished turn's background shell, a turn parked on the operator, an idle
// session, an unknown value, no file and no recorded id all hold no turn. Ties go to the turn, and
// the newest file speaks for its session.
func TestClaudeActivityMidTurnIsBusyAlone(t *testing.T) {
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-busy","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-shell","status":"shell"}`)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-idle","status":"idle"}`)
	writeStatusFile(t, dir, "14.json", `{"sessionId":"sess-waiting","status":"waiting","waitingFor":"input needed"}`)
	writeStatusFile(t, dir, "15.json", `{"sessionId":"sess-future","status":"compacting"}`)
	writeStatusFile(t, dir, "16.json", `{"sessionId":"sess-tie","status":"idle","updatedAt":1000}`)
	writeStatusFile(t, dir, "17.json", `{"sessionId":"sess-tie","status":"busy","updatedAt":1000}`)
	writeStatusFile(t, dir, "18.json", `{"sessionId":"sess-parked","status":"busy","updatedAt":1000}`)
	writeStatusFile(t, dir, "19.json", `{"sessionId":"sess-parked","status":"waiting","updatedAt":2000}`)

	activity := listClaudeActivity(cfg.Home)
	for id, want := range map[string]bool{
		"sess-busy":    true,
		"sess-shell":   false,
		"sess-idle":    false,
		"sess-waiting": false,
		"sess-future":  false,
		"sess-tie":     true,
		"sess-parked":  false,
		"sess-no-file": false,
		"":             false,
	} {
		if got := activity.isMidTurn(id); got != want {
			t.Errorf("isMidTurn(%q) = %v, want %v", id, got, want)
		}
	}
	if !activity.isWorking("sess-shell") {
		t.Error("a background shell is still working (D269)")
	}
}

// Every broken shape degrades to "not working" and says so in the log: an absent directory, an
// unreadable file, unparseable JSON, a file with no sessionId, and the live shape that carries no
// status field at all.
func TestClaudeActivityDegradesOnEveryBrokenShape(t *testing.T) {
	t.Run("no directory", func(t *testing.T) {
		h := captureLogs(t)
		activity := readClaudeActivity(filepath.Join(t.TempDir(), "nothing-here"))
		if activity.evidence("claude", "sess-1").working {
			t.Error("a missing status directory must read as not working")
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
			if activity.evidence("claude", id).working {
				t.Errorf("%q must read as not working", id)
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
		if readClaudeActivity(cfg.Home).evidence("claude", "").working {
			t.Error("a row with no recorded sessionId must read as not working")
		}
		if len(h.warnings()) != 1 {
			t.Errorf("warnings = %d, want 1 (the id-less row)", len(h.warnings()))
		}
	})
}

// Two files can carry the SAME sessionId — the live pod's plus the leftover of a pod killed mid-turn —
// and only the newest one, by the file's own updatedAt/statusUpdatedAt, is judged, whatever the
// listing order. Files tied on that stamp cannot be told apart, so any of them claiming work wins.
func TestClaudeActivityDuplicateSessionIdJudgesNewestFile(t *testing.T) {
	stamped := func(id, status string, updatedAt, statusUpdatedAt int) string {
		return fmt.Sprintf(`{"sessionId":%q,"status":%q,"updatedAt":%d,"statusUpdatedAt":%d}`,
			id, status, updatedAt, statusUpdatedAt)
	}
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	// A stale shell file listed before, then after, a newer idle one.
	writeStatusFile(t, dir, "137981.json", stamped("sess-stale-first", "shell", 1000, 1000))
	writeStatusFile(t, dir, "138.json", stamped("sess-stale-first", "idle", 2000, 2000))
	writeStatusFile(t, dir, "41.json", stamped("sess-stale-last", "idle", 2000, 2000))
	writeStatusFile(t, dir, "42.json", stamped("sess-stale-last", "shell", 1000, 1000))
	// A newer busy file outranks a stale idle one.
	writeStatusFile(t, dir, "43.json", stamped("sess-busy-newest", "idle", 1000, 1000))
	writeStatusFile(t, dir, "44.json", stamped("sess-busy-newest", "busy", 2000, 2000))
	// The newer of a file's two stamps is its recency.
	writeStatusFile(t, dir, "45.json", stamped("sess-updated-later", "shell", 3000, 1000))
	writeStatusFile(t, dir, "46.json", stamped("sess-updated-later", "idle", 2000, 2000))
	// Any stamped file is newer than one carrying neither stamp.
	writeStatusFile(t, dir, "47.json", `{"sessionId":"sess-unstamped","status":"busy"}`)
	writeStatusFile(t, dir, "48.json", stamped("sess-unstamped", "idle", 1000, 1000))
	// A tie: any file claiming work wins.
	writeStatusFile(t, dir, "49.json", stamped("sess-tie", "idle", 1000, 1000))
	writeStatusFile(t, dir, "50.json", stamped("sess-tie", "busy", 1000, 1000))

	activity := readClaudeActivity(cfg.Home)
	for id, want := range map[string]bool{
		"sess-stale-first":   false,
		"sess-stale-last":    false,
		"sess-busy-newest":   true,
		"sess-updated-later": true,
		"sess-unstamped":     false,
		"sess-tie":           true,
	} {
		if got := activity.evidence("claude", id).working; got != want {
			t.Errorf("wasWorking(%q) = %v, want %v", id, got, want)
		}
	}
}

// The pid in the filename is never a key: ~/.claude is the shared home, so a foreign pod's file for a
// DIFFERENT session id must not answer for this pod's row even when the filenames collide.
func TestClaudeActivityMatchesOnSessionIdNotFilename(t *testing.T) {
	cfg := &config.Config{}
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "51.json", `{"pid":51,"sessionId":"other-pods-session","status":"busy"}`)

	activity := readClaudeActivity(cfg.Home)
	if activity.evidence("claude", "sess-1").working {
		t.Error("a foreign session's status file must not answer for this row")
	}
	if !activity.evidence("claude", "other-pods-session").working {
		t.Error("the id inside the file is the key")
	}
}
