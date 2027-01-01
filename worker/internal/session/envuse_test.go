package session

import (
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// A turn is in flight only while Claude's newest status for the conversation is busy and its tmux is
// alive. A background shell left by a finished turn, a turn parked on the operator, an idle session,
// a dead tmux whatever its file says, a row with no sessionId and no row at all hold no turn.
func TestTurnInFlightIsABusyTurnOnALiveSession(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status string
		alive  bool
		want   bool
	}{
		{name: "busy", status: `{"sessionId":"sess-a","status":"busy"}`, alive: true, want: true},
		{name: "shell", status: `{"sessionId":"sess-a","status":"shell"}`, alive: true, want: false},
		{name: "waiting", status: `{"sessionId":"sess-a","status":"waiting","waitingFor":"input needed"}`, alive: true, want: false},
		{name: "idle", status: `{"sessionId":"sess-a","status":"idle"}`, alive: true, want: false},
		{name: "no-file", alive: true, want: false},
		{name: "busy-dead-tmux", status: `{"sessionId":"sess-a","status":"busy"}`, alive: false, want: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			l := newFakeLauncher()
			m, cfg, _ := newManager(t, l)
			dir := useClaudeHome(t, cfg)
			if tc.status != "" {
				writeStatusFile(t, dir, "11.json", tc.status)
			}
			seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
				{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning},
			}})
			l.setAlive("claude", tc.alive)
			if got := m.TurnInFlight(); got != tc.want {
				t.Errorf("TurnInFlight = %v, want %v", got, tc.want)
			}
		})
	}
}

// One busy session among idle ones is enough, and a row with no recorded sessionId never matches a
// status file — not even one whose own id is empty.
func TestTurnInFlightAnySession(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-a","status":"idle"}`)
	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-b","status":"waiting"}`)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-3", Cwd: testAbsCwd, Status: contracts.SessionRegistryStatusRunning},
	}})
	for _, n := range []string{"claude", "claude-2", "claude-3"} {
		l.setAlive(n, true)
	}
	if m.TurnInFlight() {
		t.Fatal("TurnInFlight with one idle and one waiting session = true, want false")
	}

	writeStatusFile(t, dir, "12.json", `{"sessionId":"sess-b","status":"busy","updatedAt":2000}`)
	if !m.TurnInFlight() {
		t.Error("TurnInFlight once the waiting session resumed its turn = false, want true")
	}
}

// With an empty registry there is no turn, and nothing is read.
func TestTurnInFlightEmptyRegistry(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	dir := useClaudeHome(t, cfg)
	writeStatusFile(t, dir, "11.json", `{"sessionId":"sess-a","status":"busy"}`)
	if m.TurnInFlight() {
		t.Error("TurnInFlight with no registry row = true, want false")
	}
}

// LastMessage is the newest transcript message across the rows. The registry's stored lastActivityAt
// never answers — here every row carries a restore-seeded instant later than any message, and a row
// whose transcript resolves nothing contributes nothing.
func TestLastMessageIsTheNewestTranscriptMessageNeverTheStoredFallback(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	home := t.TempDir()
	cfg.Home = home
	m.activity = newTranscriptActivity(cfg)
	restoredAt := time.Date(2026, 6, 20, 9, 0, 0, 0, time.UTC)
	older := transcriptTs.Add(-time.Hour)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: restoredAt, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-2", SessionId: "sess-b", Cwd: testAbsCwd, LastActivityAt: restoredAt, Status: contracts.SessionRegistryStatusRunning},
		{Name: "claude-3", SessionId: "sess-c", Cwd: testAbsCwd, LastActivityAt: restoredAt, Status: contracts.SessionRegistryStatusRunning},
	}})
	writeTranscriptAt(t, home, testAbsCwd, "sess-a", messageRecord(older, "earlier"))
	writeTranscriptAt(t, home, testAbsCwd, "sess-b", messageRecord(older, "first")+messageRecord(transcriptTs, "newest"))

	if got := m.LastMessage(); !got.Equal(transcriptTs) {
		t.Errorf("LastMessage = %v, want the newest transcript message %v", got, transcriptTs)
	}
}

// With no transcript to resolve, the answer is zero however recent the stored instant is.
func TestLastMessageZeroWithoutATranscript(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	cfg.Home = t.TempDir()
	m.activity = newTranscriptActivity(cfg)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "sess-a", Cwd: testAbsCwd, LastActivityAt: registryTs, Status: contracts.SessionRegistryStatusRunning},
	}})
	if got := m.LastMessage(); !got.IsZero() {
		t.Errorf("LastMessage = %v, want zero (the stored instant is no message)", got)
	}
}
