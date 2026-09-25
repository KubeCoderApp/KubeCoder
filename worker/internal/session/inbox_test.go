package session

import (
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/tmuxtest"
)

// wantInboxLine is the exact line a delivery of "hello there" writes: the stream-json user envelope
// whose content is Claude Code's cross-session wrapper, `<` and `>` unescaped, newline-terminated.
const wantInboxLine = `{"type":"user","message":{"role":"user","content":"<cross-session-message from-name=\"kubecoder\" from-mode=\"bypass\">\nhello there\n</cross-session-message>"}}` + "\n"

// inboxDir returns a fresh directory for inbox sockets. It is not t.TempDir(): a Unix socket path is
// capped at 108 bytes, and a test-named temp dir can exceed it.
func inboxDir(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "inbox")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	return dir
}

// listenInbox stands in for the inbox of the Claude process with the given pid: a real Unix-socket
// listener at <dir>/<pid>.sock handing back each connection's bytes, read to EOF.
func listenInbox(t *testing.T, dir string, pid int) <-chan string {
	t.Helper()
	ln, err := net.Listen("unix", filepath.Join(dir, strconv.Itoa(pid)+".sock"))
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	t.Cleanup(func() { ln.Close() })
	got := make(chan string, 4)
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			b, _ := io.ReadAll(conn)
			conn.Close()
			got <- string(b)
		}
	}()
	return got
}

// receive waits for the listener's next connection's bytes.
func receive(t *testing.T, got <-chan string) string {
	t.Helper()
	select {
	case line := <-got:
		return line
	case <-time.After(10 * time.Second):
		t.Fatal("the inbox received nothing")
		return ""
	}
}

// newInboxManager builds a manager tracking the interactive session "claude", its inbox sockets under
// a directory of the test's own.
func newInboxManager(t *testing.T, l *fakeLauncher) (*Manager, string) {
	t.Helper()
	m, cfg, _ := newManager(t, l)
	cfg.ClaudeInboxDir = inboxDir(t)
	if err := WriteRegistry(contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
	}}); err != nil {
		t.Fatal(err)
	}
	return m, cfg.ClaudeInboxDir
}

func TestInboxLineIsTheCrossSessionEnvelope(t *testing.T) {
	if got := string(inboxLine("hello there")); got != wantInboxLine {
		t.Errorf("inboxLine =\n%s\nwant\n%s", got, wantInboxLine)
	}
}

// The line lands on the socket of the process in the session's pane, exactly as inboxLine renders it.
func TestDeliverMessageWritesTheLineToThePaneProcessSocket(t *testing.T) {
	l := newFakeLauncher()
	l.panePids = map[string]int{"claude": 4242}
	m, dir := newInboxManager(t, l)
	got := listenInbox(t, dir, 4242)

	if err := m.DeliverMessage("claude", "hello there"); err != nil {
		t.Fatalf("DeliverMessage: %v", err)
	}
	if line := receive(t, got); line != wantInboxLine {
		t.Errorf("inbox received\n%s\nwant\n%s", line, wantInboxLine)
	}
}

// The pid is read from the pane at every delivery: once Claude is relaunched in the pane, the next
// message reaches the new process's socket and not the old one's.
func TestDeliverMessageFollowsARelaunch(t *testing.T) {
	l := newFakeLauncher()
	l.panePids = map[string]int{"claude": 4242}
	m, dir := newInboxManager(t, l)
	before := listenInbox(t, dir, 4242)
	after := listenInbox(t, dir, 5151)

	if err := m.DeliverMessage("claude", "first"); err != nil {
		t.Fatalf("DeliverMessage: %v", err)
	}
	receive(t, before)
	l.mu.Lock()
	l.panePids["claude"] = 5151
	l.mu.Unlock()
	if err := m.DeliverMessage("claude", "hello there"); err != nil {
		t.Fatalf("DeliverMessage after relaunch: %v", err)
	}
	if line := receive(t, after); line != wantInboxLine {
		t.Errorf("relaunched inbox received\n%s\nwant\n%s", line, wantInboxLine)
	}
	select {
	case line := <-before:
		t.Errorf("the old process's socket received %q after the relaunch", line)
	default:
	}
}

// A tracked session that cannot take the message — no pane (its tmux session is not alive: stopped,
// or not yet restored), no socket yet (Claude not up), or a socket file nothing listens on — answers
// ErrSessionUnavailable.
func TestDeliverMessageToAnUnreachableSessionIsUnavailable(t *testing.T) {
	for _, tc := range []struct {
		name  string
		setup func(t *testing.T, l *fakeLauncher, dir string)
	}{
		{"no pane", func(*testing.T, *fakeLauncher, string) {}},
		{"no socket", func(_ *testing.T, l *fakeLauncher, _ string) {
			l.panePids = map[string]int{"claude": 4242}
		}},
		{"socket not listening", func(t *testing.T, l *fakeLauncher, dir string) {
			l.panePids = map[string]int{"claude": 4242}
			ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: filepath.Join(dir, "4242.sock"), Net: "unix"})
			if err != nil {
				t.Fatal(err)
			}
			ln.SetUnlinkOnClose(false)
			ln.Close()
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			l := newFakeLauncher()
			m, dir := newInboxManager(t, l)
			tc.setup(t, l, dir)
			err := m.DeliverMessage("claude", "hello there")
			if !IsSessionUnavailable(err) {
				t.Errorf("DeliverMessage err = %v, want ErrSessionUnavailable", err)
			}
		})
	}
}

// A name the registry does not track answers ErrUnknownSession, and no pane is read for it.
func TestDeliverMessageToAnUntrackedNameIsUnknown(t *testing.T) {
	l := newFakeLauncher()
	l.panePids = map[string]int{"claude-2": 4242}
	m, dir := newInboxManager(t, l)
	got := listenInbox(t, dir, 4242)

	if err := m.DeliverMessage("claude-2", "hello there"); !IsUnknownSession(err) {
		t.Errorf("DeliverMessage err = %v, want ErrUnknownSession", err)
	}
	select {
	case line := <-got:
		t.Errorf("an untracked name's pane received %q", line)
	case <-time.After(100 * time.Millisecond):
	}
}

// TmuxPanePid against a real server: the pid is the process the pane's command exec'd into — the
// shape of the launch line, whose shell `exec`s claude — and the target is exact, so `claude` never
// reads `claude-2`'s pane.
func TestTmuxPanePidIsTheExecdProcess(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.Run("new-session", "-d", "-s", "claude-2", "sh", "-c", "exec sleep 300")

	if _, err := TmuxPanePid("claude"); err == nil {
		t.Errorf("TmuxPanePid(claude) found a pane with only claude-2 alive")
	}
	pid, err := TmuxPanePid("claude-2")
	if err != nil {
		t.Fatalf("TmuxPanePid(claude-2): %v", err)
	}
	deadline := time.Now().Add(10 * time.Second)
	for {
		comm, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/comm")
		if err != nil {
			t.Fatalf("read the pane process's comm: %v", err)
		}
		if strings.TrimSpace(string(comm)) == "sleep" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("pane pid %d runs %q, want the exec'd sleep", pid, strings.TrimSpace(string(comm)))
		}
		time.Sleep(10 * time.Millisecond)
	}

	srv.NewSession("claude")
	own, err := TmuxPanePid("claude")
	if err != nil {
		t.Fatalf("TmuxPanePid(claude): %v", err)
	}
	if own == pid {
		t.Errorf("TmuxPanePid(claude) = claude-2's pane pid %d", pid)
	}
}
