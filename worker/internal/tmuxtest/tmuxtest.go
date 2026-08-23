// Package tmuxtest stands up a private, throwaway tmux server for a single test — one audited copy
// of the isolation recipe, in the production tree with _test.go files as its only consumers (the
// shape of net/http/httptest). It exists because the real-tmux surfaces span packages (session,
// sessioncli, setup), which no _test.go helper can.
//
// The rule it keeps: NO test ever operates on a tmux server it did not itself create. That is a
// safety rule before it is a hygiene one — the worker gate runs inside a toolchain sidecar that
// shares /tmp with the dev container and inherits its $TMUX, so an unisolated kill-session or
// kill-server destroys the operator's live session on every `kc project test --project worker`.
//
// Isolation is ENVIRONMENTAL, not a -L/-S flag on the code under test: every production tmux call in
// the worker is socket-less (internal/session, internal/setup), so a server started under a
// test-only socket flag would not be the server the code under test talks to. Three parts, all
// load-bearing:
//
//   - TMUX and TMUX_PANE are REMOVED from the process environment. $TMUX wins over TMUX_TMPDIR
//     (verified on tmux 3.5a: with both set, a new-session lands on the server $TMUX names), so
//     leaving it in place would point the code under test straight at the inherited server.
//   - TMUX_TMPDIR points at the test's own t.TempDir(), so a socket-less tmux resolves the default
//     socket to <dir>/tmux-<uid>/default. New proves that resolution before the test runs anything
//     destructive, by asking a socket-less tmux for its own #{socket_path}.
//   - Teardown kills the server through that explicit socket path — never a bare `kill-server`,
//     which takes whatever server the ambient environment resolves to.
//
// tmux is a hard dependency: a missing binary fails the test rather than skipping it, so neither CI
// nor the sandbox can go green having silently skipped the real-tmux coverage.
package tmuxtest

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// clientTimeout bounds the two waits on the attached control-mode client (its attach handshake and
// its exit after stdin closes). It is a deadline, not a sleep: the waits return the instant tmux
// answers, and the bound only decides how long a wedged client takes to become a failure.
const clientTimeout = 10 * time.Second

// serverTimeout bounds the waits on the SERVER rather than a client: re-running a command that
// reached a server on its way out or not yet up, and New's confirmation that its probe's server is
// gone. Deadlines, not sleeps — a command tmux can serve returns on its first try, and the bound only
// decides how long a server that never settles takes to become a failure.
const (
	serverTimeout  = 15 * time.Second
	serverPollStep = 20 * time.Millisecond
)

// transientServerFailure reports whether tmux's answer means "the server you reached is not usable
// right now" rather than "your command was wrong". tmux's exit-empty default lets a server with zero
// sessions begin exiting the instant its last client leaves, so a command that connects into that
// closing window is told the server went away — and tmux reports that with the same exit status 1 as
// a genuine failure, so its message is the only thing that tells the two apart. "no server running"
// is deliberately NOT in this set: it is a settled answer, and several tests assert on it.
func transientServerFailure(out string) bool {
	return strings.Contains(out, "server exited unexpectedly") || strings.Contains(out, "lost server")
}

// runTmux runs one tmux invocation, re-running it while tmux answers with a transient server failure
// and the budget holds. Re-running is safe for every command this package issues: a command that
// reached a server on its way out changed nothing on it, because the server takes its sessions with
// it. Nothing else is retried — a settled failure is handed straight back, so the retry can neither
// hide one nor pay the whole budget for it.
func runTmux(budget time.Duration, build func() *exec.Cmd) (string, error) {
	deadline := time.Now().Add(budget)
	for {
		out, err := build().CombinedOutput()
		if err == nil || !transientServerFailure(string(out)) || time.Now().After(deadline) {
			return string(out), err
		}
		time.Sleep(serverPollStep)
	}
}

// Server is one test's private tmux server. The server itself starts lazily — tmux starts one on
// the first command that needs it and exits when its last session goes — so a test that wants the
// no-server case just refrains from creating a session (or calls Kill).
type Server struct {
	t      *testing.T
	socket string
}

// New isolates the calling test's tmux environment and returns the handle to its own throwaway
// server. It registers teardown, and it fails the test if a socket-less tmux does not resolve to
// this test's socket — the guard that stops a broken environment from letting the code under test
// loose on somebody else's server.
//
// It returns with NO server behind that socket: the probe it runs to prove the isolation starts one,
// and drain takes it back down before the test gets the handle (see drain for what rests on that).
//
// It calls t.Setenv, so a test using it can never call t.Parallel: the isolation is process-global
// environment state, and the production calls it redirects read it from the process.
func New(t *testing.T) *Server {
	t.Helper()
	dir := t.TempDir()

	// $TMUX must GO, not be overridden: it names a socket outright and beats TMUX_TMPDIR.
	for _, name := range []string{"TMUX", "TMUX_PANE"} {
		if prev, ok := os.LookupEnv(name); ok {
			t.Cleanup(func() { os.Setenv(name, prev) })
			os.Unsetenv(name)
		}
	}
	t.Setenv("TMUX_TMPDIR", dir)

	s := &Server{t: t, socket: filepath.Join(dir, fmt.Sprintf("tmux-%d", os.Getuid()), "default")}
	t.Cleanup(s.Kill)

	// Prove the isolation before any test drives a destructive command: ask a socket-less tmux —
	// resolved exactly the way every production call resolves — where its own socket is. Both halves
	// are non-mutating on whatever server they reach; chaining display-message onto start-server in
	// ONE invocation is what keeps the answer available, since an empty server exits as soon as its
	// client leaves.
	out, err := runTmux(serverTimeout, func() *exec.Cmd {
		return exec.Command("tmux", "start-server", ";", "display-message", "-p", "#{socket_path}")
	})
	if err != nil {
		t.Fatalf("tmux isolation probe failed (tmux is a hard dependency of this suite): %v\n%s", err, out)
	}
	if got := strings.TrimSpace(out); got != s.socket {
		t.Fatalf("tmux isolation probe: a socket-less tmux resolved to %q, want this test's own %q — refusing to run against a server the test did not create", got, s.socket)
	}
	s.drain()
	return s
}

// drain tears the probe's own server down and returns once nothing is behind this test's socket.
// Two properties rest on it, and neither may be left to tmux's exit-empty timing under load:
//
//   - The internal/setup launch tests need the server born of the launch under test. A tmux pane's
//     environment comes from the SERVER's global environment, captured from the client that started
//     it (verified on 3.5a: a session created with HOME=B on a server started with HOME=A gets A), so
//     a probe server still up when the launcher runs strips the launcher's HOME override from the
//     pane — silently, as a launch that simply never reaches its stub.
//   - Every NewSession caller needs no closing server for its new-session to connect into. Killing
//     the probe's server outright and confirming it gone removes that window rather than racing it.
func (s *Server) drain() {
	s.t.Helper()
	s.Kill()
	deadline := time.Now().Add(serverTimeout)
	for {
		// list-sessions never starts a server: against a dead socket it fails with "no server
		// running", and against a live one it succeeds — New has created no sessions, so success can
		// only mean the server is still up.
		if _, err := s.TryRun("list-sessions"); err != nil {
			return
		}
		if time.Now().After(deadline) {
			s.t.Fatalf("the isolation probe's tmux server was still up %s after kill-server on %s — refusing to hand back a server the test did not create", serverTimeout, s.socket)
		}
		time.Sleep(serverPollStep)
	}
}

// SocketPath is the server's socket, the one this test created.
func (s *Server) SocketPath() string { return s.socket }

// NewSession creates a detached session under the given name. Its pane holds a long-lived command
// so the session outlives its creation and the server stays up for the assertions; both die with
// the server at teardown.
func (s *Server) NewSession(name string) {
	s.t.Helper()
	s.Run("new-session", "-d", "-s", name, "sleep", "300")
}

// Sessions returns the session names live on this server, read straight from tmux rather than
// through any seam under test. An empty server has already exited, and list-sessions against a dead
// socket is an error — both mean no sessions, so both yield nil.
func (s *Server) Sessions() []string {
	s.t.Helper()
	out, err := s.TryRun("list-sessions", "-F", "#{session_name}")
	if err != nil {
		return nil
	}
	var names []string
	for _, line := range strings.Split(out, "\n") {
		if name := strings.TrimSpace(line); name != "" {
			names = append(names, name)
		}
	}
	return names
}

// Attach attaches a REAL tmux client to the named session and returns once the server reports the
// attach done, so the caller's next query sees it. The client runs in control mode (-C): it speaks
// over pipes and needs no controlling terminal, which neither the gate's container nor CI's Go stage
// has. Its stdin is held open for the rest of the test (control mode exits on EOF) and closed at
// cleanup.
func (s *Server) Attach(name string) {
	s.t.Helper()

	stdinR, stdinW, err := os.Pipe()
	if err != nil {
		s.t.Fatalf("attach %q: pipe: %v", name, err)
	}
	sink := &readyWriter{ready: make(chan struct{})}
	cmd := exec.Command("tmux", "-S", s.socket, "-C", "attach", "-t", "="+name)
	cmd.Stdin = stdinR
	cmd.Stdout = sink
	cmd.Stderr = sink
	if err := cmd.Start(); err != nil {
		s.t.Fatalf("attach %q: start tmux: %v", name, err)
	}
	stdinR.Close()

	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
	s.t.Cleanup(func() {
		stdinW.Close()
		select {
		case <-exited:
		case <-time.After(clientTimeout):
			s.t.Errorf("attached tmux client for %q did not exit after its stdin closed", name)
		}
	})

	select {
	case <-sink.ready:
	case err := <-exited:
		s.t.Fatalf("attached tmux client for %q exited before it attached: %v\n%s", name, err, sink.String())
	case <-time.After(clientTimeout):
		s.t.Fatalf("attached tmux client for %q never reported %%session-changed\n%s", name, sink.String())
	}
}

// Run runs `tmux -S <this server's socket> <args...>` and returns its combined output, failing the
// test on error. Harness commands always name the socket explicitly, so setup and assertions cannot
// reach a foreign server even if the environment were wrong; only the code under test runs
// socket-less, which is the resolution path this package exists to redirect.
func (s *Server) Run(args ...string) string {
	s.t.Helper()
	out, err := s.TryRun(args...)
	if err != nil {
		s.t.Fatalf("tmux %v: %v\n%s", args, err, out)
	}
	return out
}

// TryRun is Run without the failure: it hands back tmux's combined output and its error, for the
// cases where a nonzero tmux is the expected answer. Both it and Run wait a closing or not-yet-up
// server out on a deadline (runTmux), so a transient "server exited unexpectedly" is not an answer
// either of them reports.
func (s *Server) TryRun(args ...string) (string, error) {
	s.t.Helper()
	return runTmux(serverTimeout, func() *exec.Cmd {
		return exec.Command("tmux", append([]string{"-S", s.socket}, args...)...)
	})
}

// Kill tears the server down through its explicit socket path. It is idempotent — a test that killed
// the last session already left no server, and tmux's "no server running" is the expected answer
// there — and it is never a bare `kill-server`, which would hit whatever server the ambient
// environment resolves to.
func (s *Server) Kill() {
	exec.Command("tmux", "-S", s.socket, "kill-server").Run()
}

// readyWriter collects a control-mode client's output and closes ready the moment tmux announces the
// attach. %session-changed is the server's own notification that the client is on the session, so it
// is the handshake's completion rather than a guess about timing — no test polls or sleeps for it.
type readyWriter struct {
	mu    sync.Mutex
	buf   bytes.Buffer
	ready chan struct{}
	once  sync.Once
}

func (w *readyWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.buf.Write(p)
	if strings.Contains(w.buf.String(), "%session-changed") {
		w.once.Do(func() { close(w.ready) })
	}
	return len(p), nil
}

func (w *readyWriter) String() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.buf.String()
}
