package session

import (
	"log/slog"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// workingByName indexes a list's views by name, failing the test on a missing row.
func workingByName(t *testing.T, views []contracts.SessionView, names ...string) map[string]bool {
	t.Helper()
	got := make(map[string]bool, len(views))
	for _, v := range views {
		got[v.Name] = v.Working
	}
	for _, n := range names {
		if _, ok := got[n]; !ok {
			t.Fatalf("no view named %q in %+v", n, views)
		}
	}
	return got
}

// Every interactive row's `working` is Claude Code's own verdict for its conversation, read when the
// list is served: busy and shell work, everything else — idle, waiting, an unknown value, no status
// file at all, no recorded sessionId — does not; a dead tmux is not working whatever its file says;
// an attached client plays no part. List and ListLocal agree row for row.
func TestListProjectsWorkingFromClaudeStatus(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-busy","status":"busy"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-shell","status":"shell"}`)
	writeStatusFile(t, dir, "13.json", `{"sessionId":"sess-idle","status":"idle"}`)
	writeStatusFile(t, dir, "14.json", `{"sessionId":"sess-waiting","status":"waiting","waitingFor":"input needed"}`)
	writeStatusFile(t, dir, "15.json", `{"sessionId":"sess-future","status":"compacting"}`)
	writeStatusFile(t, dir, "16.json", `{"sessionId":"sess-dead","status":"busy"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "busy", SessionId: "sess-busy", Status: contracts.SessionRegistryStatusRunning},
		{Name: "shell", SessionId: "sess-shell", Status: contracts.SessionRegistryStatusRunning},
		{Name: "idle", SessionId: "sess-idle", Status: contracts.SessionRegistryStatusRunning},
		{Name: "waiting", SessionId: "sess-waiting", Status: contracts.SessionRegistryStatusRunning},
		{Name: "future", SessionId: "sess-future", Status: contracts.SessionRegistryStatusRunning},
		{Name: "no-file", SessionId: "sess-no-file", Status: contracts.SessionRegistryStatusRunning},
		{Name: "no-id", Status: contracts.SessionRegistryStatusRunning},
		{Name: "dead", SessionId: "sess-dead", Status: contracts.SessionRegistryStatusRunning},
	}})
	for _, n := range []string{"busy", "shell", "idle", "waiting", "future", "no-file", "no-id"} {
		l.setAlive(n, true)
	}
	l.setAttached("idle", true)

	want := map[string]bool{
		"busy": true, "shell": true,
		"idle": false, "waiting": false, "future": false, "no-file": false, "no-id": false, "dead": false,
	}
	names := make([]string, 0, len(want))
	for n := range want {
		names = append(names, n)
	}
	for path, views := range map[string][]contracts.SessionView{
		"List":      m.List().Sessions,
		"ListLocal": m.ListLocal().Sessions,
	} {
		got := workingByName(t, views, names...)
		for n, w := range want {
			if got[n] != w {
				t.Errorf("%s: %q working = %v, want %v", path, n, got[n], w)
			}
		}
	}
}

// The verdict is read when the list is served, never cached: a status file that moves between two
// lists moves the row with it.
func TestListReadsWorkingLive(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)

	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"idle"}`)
	if workingByName(t, m.List().Sessions, "claude")["claude"] {
		t.Fatal("an idle session listed as working")
	}
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-1","status":"busy"}`)
	if !workingByName(t, m.List().Sessions, "claude")["claude"] {
		t.Fatal("a session that turned busy still lists as not working")
	}
}

// infoOrAbove returns every captured record at Info or higher.
func (h *recordingHandler) infoOrAbove() []slog.Record {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]slog.Record, 0, len(h.records))
	for _, r := range h.records {
		if r.Level >= slog.LevelInfo {
			out = append(out, r)
		}
	}
	return out
}

// The list path reads quietly (ruling A2): serving a list logs no summary line and no per-row line,
// and a degraded or status-less status file — or a missing directory — raises nothing at Info or
// above however often the list is served. The restore path's loud reader is pinned by
// TestClaudeActivityDegradesOnEveryBrokenShape.
func TestListReadsClaudeStatusQuietly(t *testing.T) {
	t.Run("degraded files", func(t *testing.T) {
		l := newFakeLauncher()
		m, cfg, _ := newManager(t, l)
		dir := useClaudeHome(t, cfg)
		writeStatusFile(t, dir, "21.json", `{"sessionId":"sess-torn","status":"bu`)
		writeStatusFile(t, dir, "22.json", `{"cwd":"/work","kind":"interactive","status":"busy"}`)
		writeStatusFile(t, dir, "23.json",
			`{"pid":7,"sessionId":"sess-nostatus","cwd":"/work","kind":"interactive","entrypoint":"sdk-cli","agent":"plan-reviewer"}`)
		writeStatusFile(t, dir, "24.json", `{"sessionId":"sess-1","status":"busy"}`)
		seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
			{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning},
			{Name: "claude-2", SessionId: "sess-nostatus", Status: contracts.SessionRegistryStatusRunning},
			{Name: "claude-3", Status: contracts.SessionRegistryStatusRunning},
		}})
		l.setAlive("claude", true)
		l.setAlive("claude-2", true)
		l.setAlive("claude-3", true)

		h := captureLogs(t)
		for range 3 {
			if !workingByName(t, m.List().Sessions, "claude")["claude"] {
				t.Fatal("the busy row beside degraded files must still list as working")
			}
			m.ListLocal()
		}
		if got := h.infoOrAbove(); len(got) != 0 {
			t.Errorf("serving lists logged %d records at Info or above, want 0: %v", len(got), got)
		}
	})

	t.Run("no directory", func(t *testing.T) {
		l := newFakeLauncher()
		m, cfg, _ := newManager(t, l)
		cfg.Home = filepath.Join(t.TempDir(), "nothing-here")
		seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
			{Name: "claude", SessionId: "sess-1", Status: contracts.SessionRegistryStatusRunning},
		}})
		l.setAlive("claude", true)

		h := captureLogs(t)
		if workingByName(t, m.List().Sessions, "claude")["claude"] {
			t.Error("with no status directory a row must list as not working")
		}
		m.ListLocal()
		if got := h.infoOrAbove(); len(got) != 0 {
			t.Errorf("serving lists logged %d records at Info or above, want 0: %v", len(got), got)
		}
	})
}
