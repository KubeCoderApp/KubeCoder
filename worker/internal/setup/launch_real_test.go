package setup

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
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
//
// What the pane reaches is the claude shim (worker/cmd/claude-shim), the same binary the k3s CI
// gate's environments run: this is the one place its interactive mode runs in that gate's exact
// runtime — a login shell, a tmux pane, the launcher's HOME override — on every dev run.

// probeTimeout bounds the waits on a launched session: the shim's `start` log line, which all three
// launch tests wait on, and the report its SessionStart hook POSTs, which the two that plant the hook
// wait on as well. It is a deadline, not a sleep:
// each wait returns the instant its side arrives, and the bound only decides how long a launch that
// never lands takes to become a failure — so a bound wide enough for a loaded CI agent, where a real
// tmux server and a login shell are both slow to come up, costs a run that works nothing.
const probeTimeout = 60 * time.Second

var (
	shimBuildOnce sync.Once
	shimDir       string
	shimBuildErr  error
)

// TestMain removes the built shim after the package's tests. The build itself is lazy, so a run that
// touches no launch test builds nothing.
func TestMain(m *testing.M) {
	status := m.Run()
	if shimDir != "" {
		_ = os.RemoveAll(shimDir)
	}
	os.Exit(status)
}

// shimBinaryDir builds the shim as `claude` once per package run and returns the directory holding
// it. The suite builds it itself: the gate depends on no installed binary.
func shimBinaryDir(t *testing.T) string {
	t.Helper()
	shimBuildOnce.Do(func() {
		dir, err := os.MkdirTemp("", "setup-claude-shim")
		if err != nil {
			shimBuildErr = err
			return
		}
		shimDir = dir
		out, err := exec.Command("go", "build", "-o", filepath.Join(dir, "claude"), "../../cmd/claude-shim").CombinedOutput()
		if err != nil {
			shimBuildErr = fmt.Errorf("building the shim: %w\n%s", err, out)
		}
	})
	if shimBuildErr != nil {
		t.Fatal(shimBuildErr)
	}
	return shimDir
}

// startedSessionReport is the body the SessionStart hook POSTs, decoded here the way the worker's own
// localserver decodes it (internal/server's startedReport, which is unexported there).
type startedSessionReport struct {
	Name           string `json:"name"`
	SessionId      string `json:"sessionId"`
	Cwd            string `json:"cwd"`
	LastActivityAt string `json:"lastActivityAt"`
	Source         string `json:"source"`
}

// shimStartLine is the shim's introspection-log `start` record, reduced to the fields these tests
// read off it.
type shimStartLine struct {
	Event     string            `json:"event"`
	Mode      string            `json:"mode"`
	SessionID string            `json:"session_id"`
	Cwd       string            `json:"cwd"`
	Argv      []string          `json:"argv"`
	Env       map[string]string `json:"env"`
}

// launchProbe is the claude shim on the launched session's PATH, plus the two channels it reports
// through: its introspection log, and the test server the SessionStart hook it runs POSTs to. The
// real claude exists in neither test home (it is baked into the dev image alone), and a tmux session
// whose command exits dies with it — so the shim both makes the inner `bash -lc` body observable
// (its `start` line carries the argv, cwd, HOME and exported session name the launcher actually
// delivered) and, blocking on the pane's stdin as the real binary does, keeps the session up for the
// tmux-side assertions.
type launchProbe struct {
	logFifo string
	reports chan startedSessionReport
}

// newLaunchProbe installs the shim for a launch that will run with HOME set to home.
//
// PATH and CLAUDE_SHIM_LOG both reach the launch through ~/.profile: the launcher passes the pane
// nothing but a HOME override, and the inner command is `bash -lc` — a login shell, which reads
// ~/.profile out of whatever HOME the launch delivered. So a broken override surfaces as the probe
// never firing rather than as a silent pass.
//
// CLAUDE_SHIM_LOG names a FIFO rather than a plain file, which is what makes the first line a
// handshake with the detached session: the shim opens the log once and writes each record in a
// single write, so the reader gets the `start` line whole the instant the shim starts and nothing
// polls for the launch to land.
func newLaunchProbe(t *testing.T, home string) *launchProbe {
	t.Helper()
	dir := t.TempDir()
	fifo := filepath.Join(dir, "shim-log")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatalf("mkfifo %s: %v", fifo, err)
	}

	probe := &launchProbe{logFifo: fifo, reports: make(chan startedSessionReport, 4)}
	probe.plantSessionStartHook(t, home, dir)

	profile := fmt.Sprintf("PATH='%s':$PATH\nexport PATH\nCLAUDE_SHIM_LOG='%s'\nexport CLAUDE_SHIM_LOG\n",
		shimBinaryDir(t), fifo)
	if err := os.WriteFile(filepath.Join(home, ".profile"), []byte(profile), 0o644); err != nil {
		t.Fatal(err)
	}
	return probe
}

// plantSessionStartHook registers the worker's OWN SessionStart hook script — the text production
// installs, pointed at a test server instead of the worker's localhost report route — in the launch
// home's ~/.claude/settings.json, so the report this test asserts on is one the shim really ran that
// script to produce. The launch home is the only hook scope that carries here: the shim also reads
// /etc/claude-code/managed-settings.json, which the Go toolchain sidecar this suite runs in does not
// have.
func (p *launchProbe) plantSessionStartHook(t *testing.T, home, dir string) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var report startedSessionReport
		if err := json.NewDecoder(r.Body).Decode(&report); err != nil {
			t.Errorf("the SessionStart report did not decode: %v", err)
		}
		p.reports <- report
		w.WriteHeader(http.StatusNoContent)
	}))
	t.Cleanup(srv.Close)

	script := filepath.Join(dir, "report_session.sh")
	if err := os.WriteFile(script, []byte(hookScript(srv.URL+"/local/sessions/started")), 0o755); err != nil {
		t.Fatal(err)
	}
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	settings, err := json.Marshal(map[string]any{"hooks": map[string]any{"SessionStart": hookRegistration(script)}})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), settings, 0o644); err != nil {
		t.Fatal(err)
	}
}

// launchRecord is what the launched claude saw, off the shim's `start` line.
type launchRecord struct {
	sessionName string
	cwd         string
	home        string
	args        []string
	sessionID   string
}

// await returns the launch the shim recorded, failing the test if the launched session never reaches
// it. The FIFO is opened O_RDWR so the open never blocks on a writer and the read cannot hit EOF
// ahead of the shim; the read itself is the handshake with the detached session, so nothing polls or
// sleeps for the launch to land.
func (p *launchProbe) await(t *testing.T, srv *tmuxtest.Server) launchRecord {
	t.Helper()
	f, err := os.OpenFile(p.logFifo, os.O_RDWR, 0)
	if err != nil {
		t.Fatalf("open the shim log fifo: %v", err)
	}
	t.Cleanup(func() { f.Close() })

	read := make(chan string, 1)
	go func() {
		line, _ := bufio.NewReader(f).ReadString('\n')
		read <- line
	}()

	var raw string
	select {
	case raw = <-read:
	case <-time.After(probeTimeout):
		sessions, _ := srv.TryRun("list-sessions")
		t.Fatalf("the launched session never ran claude within %s — either the inner `bash -lc` body "+
			"failed before it (a session that dies takes its pane's error with it) or the launch env's "+
			"HOME override never reached the pane, leaving the shim off PATH.\ntmux list-sessions: %s",
			probeTimeout, strings.TrimSpace(sessions))
	}

	var start shimStartLine
	if err := json.Unmarshal([]byte(raw), &start); err != nil {
		t.Fatalf("the shim's first log line did not decode (%v): %q", err, raw)
	}
	if start.Event != "start" {
		t.Fatalf("the shim's first log line is a %q event, want start: %q", start.Event, raw)
	}
	if len(start.Argv) == 0 {
		t.Fatalf("the start line carries no argv: %q", raw)
	}
	if start.Argv[0] != "claude" {
		t.Errorf("argv[0] = %q, want claude — the name the inner command execs", start.Argv[0])
	}
	if start.Mode != "interactive" {
		t.Errorf("shim mode = %q, want interactive (a launch line carries no --print)", start.Mode)
	}
	return launchRecord{
		sessionName: start.Env[session.EnvVarSessionName],
		cwd:         start.Cwd,
		home:        start.Env["HOME"],
		args:        start.Argv[1:],
		sessionID:   start.SessionID,
	}
}

// awaitReport returns the started-session report the shim's SessionStart hook POSTed, failing the
// test if the hook never reached the server.
func (p *launchProbe) awaitReport(t *testing.T) startedSessionReport {
	t.Helper()
	select {
	case report := <-p.reports:
		return report
	case <-time.After(probeTimeout):
		t.Fatalf("no SessionStart report reached the test server within %s — the shim either found no "+
			"hook registered in the launch home or ran one that never POSTed", probeTimeout)
	}
	return startedSessionReport{}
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

// assertAttachShowsAgentTitle attaches a real client to the named session and asserts the
// client-attached hook the launch chain registered first shows the session attachTitle, then unsets
// it so the session falls back to the global #T. Both are polled on a deadline: the override holds
// for one second, far longer than a poll step.
func assertAttachShowsAgentTitle(t *testing.T, srv *tmuxtest.Server, name string) {
	t.Helper()
	titleString := func() string {
		return strings.TrimSpace(srv.Run("show-options", "-t", name, "-v", "set-titles-string"))
	}
	srv.Attach(name)
	deadline := time.Now().Add(probeTimeout)
	for titleString() != attachTitle {
		if time.Now().After(deadline) {
			t.Fatalf("set-titles-string on %q never became %q after an attach (the client-attached hook "+
				"never ran)", name, attachTitle)
		}
		time.Sleep(10 * time.Millisecond)
	}
	for titleString() != "" {
		if time.Now().After(deadline) {
			t.Fatalf("set-titles-string on %q still %q — the hook never unset its override, so the "+
				"client never sees the pane's own title", name, titleString())
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// TS-02-01 (WK-02): the launch chain proved against real tmux — the production create path
// (SpawnSession -> launchTmux -> the real wexec.OSRunner -> tmux) with nothing faked. It supersedes
// the element-by-element assertion of BuildClaudeCommand's own output: what is asserted here is what
// tmux DID with that argv — a detached session under the intended name, the chained global options in
// effect on its server, and the inner body running in the intended cwd under the launcher's HOME
// override with the per-session name exported in-band. The SessionStart half is the launch's other
// end: the worker registers that hook so a launched session reports itself back (D041), and here the
// shim really runs the worker's own script against a test server.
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
	if err := l.SpawnSession("claude-2", cwd, ""); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}

	// The handshake first: it proves the inner body ran, and the shim's blocking read on the pane's
	// stdin then holds the session up, so every tmux-side assertion below reads a settled server
	// rather than racing a pane that is on its way out.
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

	report := probe.awaitReport(t)
	if report.Name != "claude-2" {
		t.Errorf("reported name = %q, want the session name the launcher exports in-band", report.Name)
	}
	if report.SessionId != rec.sessionID {
		t.Errorf("reported sessionId = %q, want the id the running session holds, %q", report.SessionId, rec.sessionID)
	}
	if report.Cwd != cwd {
		t.Errorf("reported cwd = %q, want the launch cwd %q", report.Cwd, cwd)
	}
	if _, err := time.Parse(time.RFC3339, report.LastActivityAt); err != nil {
		t.Errorf("reported lastActivityAt = %q, want an RFC3339 stamp (%v)", report.LastActivityAt, err)
	}
	if report.Source != "startup" {
		t.Errorf("reported source = %q, want startup (a fresh launch)", report.Source)
	}

	assertAttachShowsAgentTitle(t, srv, "claude-2")
}

// TS-02-02: the resume argv reaches the real claude as composed, through a real login shell — and the
// cwd survives the trip whole. Both need a real shell to mean anything: a launch cwd containing a
// space (Claude reports whatever directory the operator worked in, D081) is one `cd` argument only
// because shellQuote made it one, and an assertion on the composed string cannot tell that apart from
// a cd that would take two arguments and fail. launchTmux is the entry point because the resume
// DECISION logic above it (survival poll, fresh fallback) keeps its own seams — what is under test
// here is the argv and the env it is launched with. The report the session's SessionStart hook sends
// carries the id the argv named.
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
	if err := l.launchTmux("claude-2", "8c1f-abc", cwd, session.NudgeNone, ""); err != nil {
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
	if rec.home != home {
		t.Errorf("resumed claude saw HOME = %q, want the launcher's override %q", rec.home, home)
	}
	if rec.sessionName != "claude-2" {
		t.Errorf("%s in the resumed session = %q, want claude-2", session.EnvVarSessionName, rec.sessionName)
	}
	want := []string{"--resume", "8c1f-abc", "--dangerously-skip-permissions"}
	if len(rec.args) != len(want) || rec.args[0] != want[0] || rec.args[1] != want[1] || rec.args[2] != want[2] {
		t.Errorf("resumed claude argv = %v, want %v", rec.args, want)
	}

	report := probe.awaitReport(t)
	if report.SessionId != "8c1f-abc" {
		t.Errorf("reported sessionId = %q, want the id --resume named", report.SessionId)
	}
	if report.Source != "resume" {
		t.Errorf("reported source = %q, want resume (a --resume launch)", report.Source)
	}
}
