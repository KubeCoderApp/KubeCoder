package setup

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
	"github.com/pvginkel/KubeCoder/worker/internal/tmuxtest"
)

// The launch chain below runs REAL tmux (per the real-implementation testing policy): each test owns
// a throwaway server it creates through tmuxtest and tears down completely, and none of them ever
// touches a server it did not create. The launcher is wired to the real wexec.OSRunner and hands tmux
// the argv the worker ships — no socket or other test-only parameter is threaded through production
// code; tmuxtest redirects the socket-less resolution through the environment.
//
// These tests must create the server themselves rather than join one tmuxtest already started: a tmux
// pane's environment comes from the SERVER's global environment, captured from the client that
// started it, so only a server born of this very launch carries the launcher's HOME override into the
// pane (the same mechanic that made the launcher export the session name in-band, WK-02).

// probeTimeout bounds the wait for the launched session to reach the claude stub, for all three
// launch tests (they share launchProbe.await). It is a deadline, not a sleep: the read returns the
// instant the stub writes, and the bound only decides how long a launch that never lands takes to
// become a failure — so a bound wide enough for a loaded CI agent, where a real tmux server and a
// login shell are both slow to come up, costs a run that works nothing.
const probeTimeout = 60 * time.Second

// launchProbe is a stub `claude` on the launched session's PATH, plus the FIFO it reports through.
// The real claude exists in neither test home (it is baked into the dev image alone), and a tmux
// session whose command exits dies with it — so the stub both makes the inner `bash -lc` body
// observable (its argv, $PWD, $HOME and the exported session name are what the launcher actually
// delivered) and keeps the session up for the tmux-side assertions.
type launchProbe struct{ fifo string }

// newLaunchProbe installs the stub for a launch that will run with HOME set to home.
//
// It goes on PATH through ~/.profile because the inner command is `bash -lc` — a LOGIN shell, and
// Debian's /etc/profile (CI's golang:1.26-bookworm stage) rewrites PATH outright, discarding
// anything the caller exported. ~/.profile is read after /etc/profile, so it is the one hook that
// holds in both test homes. Reaching it at all depends on the launch's HOME override, so a broken
// override surfaces as the probe never firing.
func newLaunchProbe(t *testing.T, home string) *launchProbe {
	t.Helper()
	dir := t.TempDir()
	fifo := filepath.Join(dir, "claude-ran")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatalf("mkfifo %s: %v", fifo, err)
	}
	bin := filepath.Join(dir, "bin")
	if err := os.MkdirAll(bin, 0o755); err != nil {
		t.Fatal(err)
	}
	// One printf, one line per field: the whole record is a single write far below PIPE_BUF, so the
	// reader's single read cannot see a torn record. $# precedes the argv so the reader can tell an
	// argument that arrived whole from one the shell split.
	stub := fmt.Sprintf(`#!/bin/sh
printf '%%s\n' "$KUBECODER_SESSION_NAME" "$PWD" "$HOME" "$#" "$@" > '%s'
exec sleep 300
`, fifo)
	if err := os.WriteFile(filepath.Join(bin, "claude"), []byte(stub), 0o755); err != nil {
		t.Fatal(err)
	}
	profile := fmt.Sprintf("PATH='%s':$PATH\nexport PATH\n", bin)
	if err := os.WriteFile(filepath.Join(home, ".profile"), []byte(profile), 0o644); err != nil {
		t.Fatal(err)
	}
	return &launchProbe{fifo: fifo}
}

// launchRecord is what the launched claude saw.
type launchRecord struct {
	sessionName string
	cwd         string
	home        string
	args        []string
}

// await returns the stub's record, failing the test if the launched session never reaches it. The
// FIFO is opened O_RDWR so the open never blocks on a writer and the read cannot hit EOF ahead of
// the stub; the read itself is the handshake with the detached session, so nothing polls or sleeps
// for the launch to land.
func (p *launchProbe) await(t *testing.T, srv *tmuxtest.Server) launchRecord {
	t.Helper()
	f, err := os.OpenFile(p.fifo, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open probe fifo: %v", err)
	}
	t.Cleanup(func() { f.Close() })

	read := make(chan string, 1)
	go func() {
		buf := make([]byte, 4096)
		n, _ := f.Read(buf)
		read <- string(buf[:n])
	}()

	var raw string
	select {
	case raw = <-read:
	case <-time.After(probeTimeout):
		sessions, _ := srv.TryRun("list-sessions")
		t.Fatalf("the launched session never ran claude within %s — either the inner `bash -lc` body "+
			"failed before it (a session that dies takes its pane's error with it) or the launch env's "+
			"HOME override never reached the pane, leaving the stub off PATH.\ntmux list-sessions: %s",
			probeTimeout, strings.TrimSpace(sessions))
	}

	lines := strings.Split(strings.TrimSuffix(raw, "\n"), "\n")
	if len(lines) < 4 {
		t.Fatalf("probe record = %q, want name/cwd/home/argc lines", raw)
	}
	argc, err := strconv.Atoi(lines[3])
	if err != nil {
		t.Fatalf("probe argc = %q (%v), record %q", lines[3], err, raw)
	}
	if len(lines) != 4+argc {
		t.Fatalf("probe recorded %d argv lines for $# = %d — an argument carries a newline: %q", len(lines)-4, argc, raw)
	}
	return launchRecord{sessionName: lines[0], cwd: lines[1], home: lines[2], args: lines[4:]}
}

// assertTitleChainTookEffect asserts the two `;`-chained set-option commands landed on the server the
// launch created. Neither value can be read off an untouched server: tmux ships set-titles `off` and
// set-titles-string `#S:#I:#W - "#T" #{session_alerts}`.
func assertTitleChainTookEffect(t *testing.T, srv *tmuxtest.Server) {
	t.Helper()
	if got := strings.TrimSpace(srv.Run("show-options", "-gv", "set-titles")); got != "on" {
		t.Errorf("global set-titles = %q, want on (the chained set-option never took effect)", got)
	}
	if got := strings.TrimSpace(srv.Run("show-options", "-gv", "set-titles-string")); got != "#T" {
		t.Errorf("global set-titles-string = %q, want #T (Claude's pane title must reach the outer terminal)", got)
	}
}

// TS-02-01 (WK-02): the launch chain proved against real tmux — the production create path
// (SpawnSession -> launchTmux -> the real wexec.OSRunner -> tmux) with nothing faked. It supersedes
// the element-by-element assertion of BuildClaudeCommand's own output: what is asserted here is what
// tmux DID with that argv — a detached session under the intended name, the chained global options in
// effect on its server, and the inner body running in the intended cwd under the launcher's HOME
// override with the per-session name exported in-band.
func TestSpawnSessionLaunchChainAgainstRealTmux(t *testing.T) {
	srv := tmuxtest.New(t)
	home := t.TempDir()
	cwd := filepath.Join(t.TempDir(), "proj")
	if err := os.MkdirAll(cwd, 0o755); err != nil {
		t.Fatal(err)
	}
	probe := newLaunchProbe(t, home)

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	l := NewLauncher(cfg, wexec.OSRunner{})
	if err := l.SpawnSession("claude-2", cwd); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}

	// The handshake first: it proves the inner body ran, and the stub's `exec sleep` then holds the
	// session up, so every tmux-side assertion below reads a settled server rather than racing a pane
	// that is on its way out.
	rec := probe.await(t, srv)
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Fatalf("sessions after the launch = %v, want [claude-2] — the -s name tmux really registered", got)
	}
	if got := strings.TrimSpace(srv.Run("list-sessions", "-F", "#{session_attached}")); got != "0" {
		t.Errorf("session_attached = %q, want 0 (new-session -d leaves the session detached)", got)
	}
	assertTitleChainTookEffect(t, srv)

	if rec.sessionName != "claude-2" {
		t.Errorf("%s in the launched session = %q, want claude-2", session.EnvVarSessionName, rec.sessionName)
	}
	if rec.cwd != cwd {
		t.Errorf("launched claude ran in %q, want the launch cwd %q", rec.cwd, cwd)
	}
	if rec.home != home {
		t.Errorf("launched claude saw HOME = %q, want the launcher's override %q", rec.home, home)
	}
	if len(rec.args) != 1 || rec.args[0] != "--dangerously-skip-permissions" {
		t.Errorf("launched claude argv = %v, want [--dangerously-skip-permissions] (a fresh launch never resumes)", rec.args)
	}
}

// TS-02-02: the resume argv reaches the real claude as composed, through a real login shell — and the
// cwd survives the trip whole. Both need a real shell to mean anything: a launch cwd containing a
// space (Claude reports whatever directory the operator worked in, D081) is one `cd` argument only
// because shellQuote made it one, and an assertion on the composed string cannot tell that apart from
// a cd that would take two arguments and fail. launchTmux is the entry point because the resume
// DECISION logic above it (survival poll, fresh fallback) keeps its own seams — what is under test
// here is the argv and the env it is launched with.
func TestLaunchTmuxResumeArgvReachesTheRealClaude(t *testing.T) {
	srv := tmuxtest.New(t)
	home := t.TempDir()
	cwd := filepath.Join(t.TempDir(), "my proj")
	if err := os.MkdirAll(cwd, 0o755); err != nil {
		t.Fatal(err)
	}
	probe := newLaunchProbe(t, home)

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	l := NewLauncher(cfg, wexec.OSRunner{})
	if err := l.launchTmux("claude-2", "8c1f-abc", cwd, false); err != nil {
		t.Fatalf("launchTmux: %v", err)
	}

	rec := probe.await(t, srv)
	if got := srv.Sessions(); len(got) != 1 || got[0] != "claude-2" {
		t.Fatalf("sessions after the resume launch = %v, want [claude-2]", got)
	}
	assertTitleChainTookEffect(t, srv)

	if rec.cwd != cwd {
		t.Errorf("resumed claude ran in %q, want the spaced launch cwd %q verbatim", rec.cwd, cwd)
	}
	want := []string{"--resume", "8c1f-abc", "--dangerously-skip-permissions"}
	if len(rec.args) != len(want) || rec.args[0] != want[0] || rec.args[1] != want[1] || rec.args[2] != want[2] {
		t.Errorf("resumed claude argv = %v, want %v", rec.args, want)
	}
}
