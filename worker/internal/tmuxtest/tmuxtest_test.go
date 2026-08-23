package tmuxtest

import (
	"net"
	"os/exec"
	"strings"
	"testing"
)

// The helper's own coverage. Everything else in the worker uses tmuxtest to reach real tmux; these
// tests are what stop the helper's two guards — the transient-failure retry and New's drain — from
// silently stopping doing their job, since a suite they no longer protect still passes on a quiet
// machine and only reds under load, on CI, weeks later.

// The retry exists for one signature: tmux reports a server that went away mid-command with the same
// exit status 1 as a command that was simply wrong, so the message is what tells them apart. The
// stub stands in for tmux because the window the retry covers cannot be opened on demand.
func TestRunTmuxWaitsThroughATransientServerFailure(t *testing.T) {
	calls := 0
	out, err := runTmux(serverTimeout, func() *exec.Cmd {
		calls++
		if calls == 1 {
			return exec.Command("sh", "-c", `echo "server exited unexpectedly" >&2; exit 1`)
		}
		return exec.Command("sh", "-c", "echo settled")
	})
	if err != nil {
		t.Fatalf("runTmux = %v, want the retry to reach the settled server\n%s", err, out)
	}
	if calls != 2 {
		t.Errorf("attempts = %d, want 2 — the first answer was a closing server, not a failure", calls)
	}
	if got := strings.TrimSpace(out); got != "settled" {
		t.Errorf("out = %q, want the successful attempt's output", got)
	}
}

// A settled failure must come straight back: retrying one would hide it and spend the whole budget
// doing so. "no server running" is the case that matters most — several tests assert on it.
func TestRunTmuxReturnsASettledFailureAtOnce(t *testing.T) {
	calls := 0
	out, err := runTmux(serverTimeout, func() *exec.Cmd {
		calls++
		return exec.Command("sh", "-c", `echo "no server running on /nowhere" >&2; exit 1`)
	})
	if err == nil {
		t.Fatalf("runTmux = (%q, nil), want the failure handed back", out)
	}
	if calls != 1 {
		t.Errorf("attempts = %d, want 1 — a settled failure is not a closing server", calls)
	}
}

// The wait is bounded: a server that never settles becomes a failure instead of hanging the suite.
func TestRunTmuxGivesUpAtItsBudget(t *testing.T) {
	calls := 0
	if _, err := runTmux(0, func() *exec.Cmd {
		calls++
		return exec.Command("sh", "-c", `echo "server exited unexpectedly" >&2; exit 1`)
	}); err == nil {
		t.Fatal("runTmux on an exhausted budget = nil, want the transient failure handed back")
	}
	if calls != 1 {
		t.Errorf("attempts = %d, want 1 — an exhausted budget stops at the first answer", calls)
	}
}

// New hands back a socket with no server behind it. The internal/setup launch tests rest on it (a
// pane's environment comes from the server's global environment, so only a server born of the launch
// carries the launcher's HOME override into the pane), and it is what leaves NewSession no closing
// server to connect into. Proved by a connect attempt rather than by the list-sessions the drain
// itself asks: tmux does NOT unlink the socket when a server exits, so the file proves nothing and a
// refused connection is the independent evidence.
func TestNewLeavesNoServerBehindIt(t *testing.T) {
	srv := New(t)
	if c, err := net.Dial("unix", srv.SocketPath()); err == nil {
		c.Close()
		t.Fatalf("a tmux server is still listening on %s after New", srv.SocketPath())
	}
}

// ...and the isolation survives the drain: a socket-less tmux — resolved exactly the way every
// production call in the worker resolves — still lands on this test's own socket, and a session
// created after the drain is on that same server.
func TestNewKeepsSocketLessTmuxOnThisTestsSocket(t *testing.T) {
	srv := New(t)
	srv.NewSession("claude")

	out, err := exec.Command("tmux", "display-message", "-p", "#{socket_path}").CombinedOutput()
	if err != nil {
		t.Fatalf("socket-less tmux: %v\n%s", err, out)
	}
	if got := strings.TrimSpace(string(out)); got != srv.SocketPath() {
		t.Fatalf("socket-less tmux resolved to %q, want this test's own %q", got, srv.SocketPath())
	}
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude" {
		t.Errorf("sessions = %v, want [claude] on the socket the code under test reaches", got)
	}
}
