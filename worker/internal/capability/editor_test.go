package capability

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// -- the stand-in --

// serveWebBanner is what `code serve-web` 1.151.0 printed at every start in the dev container, before
// it listened or refused to.
var serveWebBanner = []string{
	"*",
	"* Visual Studio Code Server",
	"*",
	"* By using the software, you agree to",
	"* the Visual Studio Code Server License Terms (https://aka.ms/vscode-server-license) and",
	"* the Microsoft Privacy Statement (https://privacy.microsoft.com/en-US/privacystatement).",
	"*",
}

// serveWebAddrInUse is the line `code serve-web` printed, and then exited 1, when started over a
// socket file an earlier run left with no process holding it.
const serveWebAddrInUse = `[2026-12-21 22:16:16] error could not listen on socket/pipe: Os { code: 98, kind: AddrInUse, message: "Address already in use" }`

// standInMode is what one stand-in start does.
type standInMode int

const (
	// standInServes listens on the socket from its start, as the real editor does — unless a socket
	// file is already there, which it refuses and exits over.
	standInServes standInMode = iota
	// standInCrashes prints the banner and exits at once, without listening.
	standInCrashes
	// standInHangs prints the banner and never listens, until the test ends it.
	standInHangs
)

// standInEditor stands in for `code serve-web` behind the editor's spawn seam, shaped from the real
// one probed in the dev container (code 1.151.0): it prints the licence banner, refuses to listen over
// a socket file an earlier run left and exits with serve-web's own line, and otherwise listens on the
// socket from its start and leaves the file behind when it exits. Every connection it accepts is read
// until the caller closes it, so a test sees what the supervisor sent the editor.
type standInEditor struct {
	args, env []string

	out  *io.PipeReader
	w    *io.PipeWriter
	done chan struct{}
	once sync.Once
	ln   *net.UnixListener
	// settled is closed once the start has listened, refused or given up, so nothing it does can
	// land in a test's temp dir after the test released it.
	settled chan struct{}

	mu       sync.Mutex
	accepted int
	closed   int
	received int
	reaps    int
}

func startStandIn(mode standInMode, socket string, args, env []string) *standInEditor {
	r, w := io.Pipe()
	p := &standInEditor{args: args, env: env, out: r, w: w, done: make(chan struct{}), settled: make(chan struct{})}
	go func() {
		defer close(p.settled)
		for _, line := range serveWebBanner {
			p.say(line)
		}
		switch mode {
		case standInCrashes:
			p.exit()
			return
		case standInHangs:
			return
		}
		ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: socket, Net: "unix"})
		if err != nil {
			if errors.Is(err, syscall.EADDRINUSE) {
				p.say(serveWebAddrInUse)
			} else {
				p.say("[2026-12-21 22:16:16] error could not listen on socket/pipe: " + err.Error())
			}
			p.exit()
			return
		}
		// serve-web leaves its socket file behind when it exits.
		ln.SetUnlinkOnClose(false)
		p.mu.Lock()
		select {
		case <-p.done:
			// Ended before it came up.
			_ = ln.Close()
			p.mu.Unlock()
			return
		default:
		}
		p.ln = ln
		p.mu.Unlock()
		p.say("Web UI available on " + socket)
		go p.serve(ln)
	}()
	return p
}

// serve accepts connections until the listener closes, counting the bytes each carries.
func (p *standInEditor) serve(ln *net.UnixListener) {
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		p.mu.Lock()
		p.accepted++
		p.mu.Unlock()
		go func() {
			n, _ := io.Copy(io.Discard, conn)
			_ = conn.Close()
			p.mu.Lock()
			p.received += int(n)
			p.closed++
			p.mu.Unlock()
		}()
	}
}

func (p *standInEditor) Output() io.Reader     { return p.out }
func (p *standInEditor) Done() <-chan struct{} { return p.done }
func (p *standInEditor) Reap() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.reaps++
}

func (p *standInEditor) say(line string) { _, _ = io.WriteString(p.w, line+"\n") }

// exit ends the stand-in: its socket stops listening (the file stays), its output closes and it
// reads as exited. Idempotent.
func (p *standInEditor) exit() {
	p.once.Do(func() {
		p.mu.Lock()
		if p.ln != nil {
			_ = p.ln.Close()
		}
		close(p.done)
		p.mu.Unlock()
		_ = p.w.Close()
	})
}

func (p *standInEditor) counts() (accepted, closed, received, reaps int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.accepted, p.closed, p.received, p.reaps
}

// -- harness --

// newTestEditor builds an Editor over a t.TempDir() work root and socket, with no real sleeps and a
// short probe interval. Its launch folder is <work root>/proj.
func newTestEditor(t *testing.T) *Editor {
	t.Helper()
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot:   filepath.Join(root, "work"),
		Home:       filepath.Join(root, "home"),
		VscodeData: filepath.Join(root, "home", ".vscode-cli-data"),
	})
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	cfg.EditorSocket = filepath.Join(root, "editor.sock")
	e := NewEditor(cfg)
	e.sleep = func(ctx context.Context, _ time.Duration) bool { return ctx.Err() == nil }
	e.probeInterval = time.Millisecond
	return e
}

// scriptedEditors installs a spawn seam that starts a stand-in in the mode plan gives the nth start
// (from 0), delivered on the returned channel. The release func ends every stand-in it made, and
// refuses any later start, so a cancelled supervisor is never left waiting on one.
func scriptedEditors(e *Editor, plan func(n int) standInMode) (<-chan *standInEditor, func()) {
	procs := make(chan *standInEditor, 64)
	var mu sync.Mutex
	var live []*standInEditor
	released := false
	e.spawn = func(args, env []string) (editorProc, error) {
		mu.Lock()
		if released {
			mu.Unlock()
			return nil, errors.New("the test released its stand-ins")
		}
		p := startStandIn(plan(len(live)), e.cfg.EditorSocket, args, env)
		live = append(live, p)
		mu.Unlock()
		select {
		case procs <- p:
		default:
		}
		return p, nil
	}
	return procs, func() {
		mu.Lock()
		defer mu.Unlock()
		released = true
		for _, p := range live {
			p.exit()
		}
		for _, p := range live {
			<-p.settled
		}
	}
}

// superviseEditor starts Run and returns the stop that cancels it, releases any stand-in it is
// waiting on, and waits for it to return. The test's cleanup stops it too.
func superviseEditor(t *testing.T, e *Editor, release func()) func() {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { e.Run(ctx); close(done) }()
	var once sync.Once
	stop := func() {
		once.Do(func() {
			cancel()
			release()
			select {
			case <-done:
			case <-time.After(2 * time.Second):
				t.Error("the editor supervisor did not stop")
			}
		})
	}
	t.Cleanup(stop)
	return stop
}

// recordStates makes every status poke append the status it published.
func recordStates(e *Editor) func() []contracts.EditorStatus {
	var mu sync.Mutex
	var seen []contracts.EditorStatus
	// The poke fires under e.mu, inside set(), so it reads the field directly.
	e.statusSignal = func() {
		mu.Lock()
		defer mu.Unlock()
		seen = append(seen, e.status)
	}
	return func() []contracts.EditorStatus {
		mu.Lock()
		defer mu.Unlock()
		return append([]contracts.EditorStatus(nil), seen...)
	}
}

func waitForEditorState(t *testing.T, e *Editor, state contracts.EditorState) contracts.EditorStatus {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if status := e.Status(); status.State == state {
			return status
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("editor state = %q, want %q", e.Status().State, state)
	return contracts.EditorStatus{}
}

func nextStandIn(t *testing.T, procs <-chan *standInEditor) *standInEditor {
	t.Helper()
	select {
	case p := <-procs:
		return p
	case <-time.After(2 * time.Second):
		t.Fatal("the supervisor started no editor")
		return nil
	}
}

// leaveSocket leaves a socket file at path with nothing holding it, as an exited editor does.
func leaveSocket(t *testing.T, path string) {
	t.Helper()
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	ln.SetUnlinkOnClose(false)
	_ = ln.Close()
}

// -- the start --

func TestEditorArgsAreTheProbedServeWebStart(t *testing.T) {
	e := newTestEditor(t)
	var args []string
	_, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	spawn := e.spawn
	e.spawn = func(a, env []string) (editorProc, error) {
		args = a
		return spawn(a, env)
	}
	superviseEditor(t, e, release)
	waitForEditorState(t, e, contracts.EditorStateRunning)

	want := []string{
		"serve-web",
		"--socket-path", e.cfg.EditorSocket,
		"--without-connection-token",
		"--accept-server-license-terms",
		"--server-base-path", "/code/ns-proj-abc123",
		"--disable-telemetry",
		"--default-folder", e.cfg.LaunchCwd(),
	}
	if !reflect.DeepEqual(args, want) {
		t.Errorf("argv =\n  %q\nwant\n  %q", args, want)
	}
	// The server keeps its data in ~/.vscode-server, the CLI data dir rides the environment, VS Code's
	// own token stays off, and nothing of Copilot is turned off.
	for _, arg := range args {
		lower := strings.ToLower(arg)
		for _, banned := range []string{"--server-data-dir", "--cli-data-dir", "--connection-token=", "--connection-token-file", "copilot", "chat"} {
			if strings.Contains(lower, banned) {
				t.Errorf("argv carries %q", arg)
			}
		}
	}
	if slices.Index(args, "--connection-token") >= 0 {
		t.Errorf("argv carries --connection-token: %q", args)
	}
}

func TestEditorLaunchFollowsTheDeepLinksRule(t *testing.T) {
	for _, tc := range []struct {
		name     string
		files    []string
		dirs     []string
		wantFlag string
		wantFile string // "" → the folder itself
	}{
		{name: "no workspace file opens the folder", files: []string{"README.md"}, wantFlag: "--default-folder"},
		{name: "one workspace file opens it", files: []string{"proj.code-workspace", "README.md"}, wantFlag: "--default-workspace", wantFile: "proj.code-workspace"},
		{name: "two workspace files open the folder", files: []string{"a.code-workspace", "b.code-workspace"}, wantFlag: "--default-folder"},
		{name: "a folder named like a workspace is no workspace", dirs: []string{"x.code-workspace"}, wantFlag: "--default-folder"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newTestEditor(t)
			dir := e.cfg.LaunchCwd()
			for _, f := range tc.files {
				if err := os.WriteFile(filepath.Join(dir, f), []byte("{}"), 0o644); err != nil {
					t.Fatal(err)
				}
			}
			for _, d := range tc.dirs {
				if err := os.MkdirAll(filepath.Join(dir, d), 0o755); err != nil {
					t.Fatal(err)
				}
			}
			flag, path := editorLaunch(e.cfg)
			want := dir
			if tc.wantFile != "" {
				want = filepath.Join(dir, tc.wantFile)
			}
			if flag != tc.wantFlag || path != want {
				t.Errorf("launch = %s %s, want %s %s", flag, path, tc.wantFlag, want)
			}
		})
	}
}

// The base path names the environment by its id: the display name is no part of it.
func TestEditorBasePathIsTheEnvID(t *testing.T) {
	e := newTestEditor(t)
	e.cfg.EnvName = "My Env"
	var args []string
	_, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	spawn := e.spawn
	e.spawn = func(a, env []string) (editorProc, error) {
		args = a
		return spawn(a, env)
	}
	superviseEditor(t, e, release)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	if i := slices.Index(args, "--server-base-path"); i < 0 || args[i+1] != "/code/"+e.cfg.Env.EnvId {
		t.Errorf("argv = %q, want --server-base-path /code/%s", args, e.cfg.Env.EnvId)
	}
}

func TestEditorStartsWithTheTunnelsEnvironment(t *testing.T) {
	t.Setenv("KUBECODER_EDITOR_TEST_MARK", "from-the-worker")
	e := newTestEditor(t)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)

	for _, want := range []string{
		"KUBECODER_EDITOR_TEST_MARK=from-the-worker",
		"VSCODE_CLI_DATA_DIR=" + e.cfg.VscodeDataDir,
	} {
		if slices.Index(p.env, want) < 0 {
			t.Errorf("editor environment is missing %q", want)
		}
	}
	if !reflect.DeepEqual(p.env, cliEnv(e.cfg)) {
		t.Errorf("editor environment differs from the tunnel's")
	}
}

// -- states --

func TestEditorIsStartingBeforeItsFirstStart(t *testing.T) {
	e := NewEditor(internaltest.MakeConfig(internaltest.SettingsOpts{}))
	if got := e.Status(); got.State != contracts.EditorStateStarting || got.Opens != nil {
		t.Errorf("status = %+v, want starting with no opens", got)
	}
}

func TestEditorRunsOnceItsSocketAcceptsAConnection(t *testing.T) {
	e := newTestEditor(t)
	if err := os.WriteFile(filepath.Join(e.cfg.LaunchCwd(), "proj.code-workspace"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	states := recordStates(e)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)

	status := waitForEditorState(t, e, contracts.EditorStateRunning)
	want := filepath.Join(e.cfg.LaunchCwd(), "proj.code-workspace")
	if status.Opens == nil || *status.Opens != want {
		t.Errorf("opens = %v, want %q", status.Opens, want)
	}
	got := states()
	if len(got) != 2 || got[0].State != contracts.EditorStateStarting || got[1].State != contracts.EditorStateRunning {
		t.Fatalf("poked states = %+v, want starting then running", got)
	}
	if got[0].Opens != nil {
		t.Errorf("a starting editor reports opens %q", *got[0].Opens)
	}

	// The check behind `running` is a connection closed with nothing sent: any HTTP request starts
	// the server's download.
	deadline := time.Now().Add(2 * time.Second)
	for {
		accepted, closed, received, _ := p.counts()
		if accepted >= 1 && closed == accepted {
			if received != 0 {
				t.Errorf("the supervisor sent the editor %d bytes, want none", received)
			}
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("accepted %d, closed %d: the probe's connection never closed", accepted, closed)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestEditorStaysStartingWhileItsSocketDoesNotAnswer(t *testing.T) {
	e := newTestEditor(t)
	recordSleeps(e, 1)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInHangs })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)

	waitForEditorState(t, e, contracts.EditorStateStarting)
	time.Sleep(50 * time.Millisecond) // fifty probe intervals
	if got := e.Status().State; got != contracts.EditorStateStarting {
		t.Fatalf("state = %q with no socket answering, want starting", got)
	}
	p.exit()
	waitForEditorState(t, e, contracts.EditorStateFailed)
}

func TestEditorExitReadsFailedAndItsLeftoversAreReaped(t *testing.T) {
	e := newTestEditor(t)
	recordSleeps(e, 1)
	states := recordStates(e)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)

	p.exit()
	status := waitForEditorState(t, e, contracts.EditorStateFailed)
	if status.Opens != nil {
		t.Errorf("a failed editor reports opens %q", *status.Opens)
	}
	if _, _, _, reaps := p.counts(); reaps != 1 {
		t.Errorf("reaps = %d, want 1 once the editor exited", reaps)
	}
	got := states()
	if n := len(got); n != 3 || got[2].State != contracts.EditorStateFailed {
		t.Errorf("poked states = %+v, want starting, running, failed", got)
	}
}

// The stand-in refuses a socket file an earlier run left, as serve-web does — which is what makes the
// supervisor's own removal of one observable.
func TestStandInRefusesASocketAnEarlierRunLeft(t *testing.T) {
	socket := filepath.Join(t.TempDir(), "editor.sock")
	leaveSocket(t, socket)
	p := startStandIn(standInServes, socket, nil, nil)
	t.Cleanup(p.exit)
	output := make(chan string, 1)
	go func() {
		out, _ := io.ReadAll(p.Output())
		output <- string(out)
	}()
	select {
	case out := <-output:
		if !strings.Contains(out, serveWebAddrInUse) {
			t.Errorf("output = %q, want serve-web's AddrInUse line", out)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the stand-in listened over a leftover socket")
	}
	select {
	case <-p.Done():
	default:
		t.Error("the stand-in did not exit over a leftover socket")
	}
}

// A socket file left by the editor's own exit, or before the worker started at all (a restart of the
// dev container keeps the folder), never stops the next start.
func TestEditorStartsOverTheSocketAnEarlierRunLeft(t *testing.T) {
	e := newTestEditor(t)
	leaveSocket(t, e.cfg.EditorSocket)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)

	first := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	first.exit()
	if _, err := os.Lstat(e.cfg.EditorSocket); err != nil {
		t.Fatalf("the exited stand-in left no socket file: %v", err)
	}

	second := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	select {
	case <-second.Done():
		t.Fatal("the restarted editor exited over the socket its last run left")
	default:
	}
}

func TestEditorSpawnErrorReadsFailedAndRetries(t *testing.T) {
	e := newTestEditor(t)
	states := recordStates(e)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	spawn := e.spawn
	var calls int
	e.spawn = func(a, env []string) (editorProc, error) {
		calls++
		if calls == 1 {
			return nil, errors.New("exec: \"code\": executable file not found in $PATH")
		}
		return spawn(a, env)
	}
	superviseEditor(t, e, release)
	nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)

	got := states()
	if len(got) < 3 || got[0].State != contracts.EditorStateFailed || got[1].State != contracts.EditorStateStarting {
		t.Errorf("poked states = %+v, want failed, then starting and running", got)
	}
}

// -- supervision --

// recordSleeps replaces the sleep seam with one that records each backoff and, at the limit-th, parks
// until the supervisor is cancelled.
func recordSleeps(e *Editor, limit int) func() []time.Duration {
	var mu sync.Mutex
	var sleeps []time.Duration
	e.sleep = func(ctx context.Context, d time.Duration) bool {
		mu.Lock()
		sleeps = append(sleeps, d)
		n := len(sleeps)
		mu.Unlock()
		if n >= limit {
			<-ctx.Done()
			return false
		}
		return ctx.Err() == nil
	}
	return func() []time.Duration {
		mu.Lock()
		defer mu.Unlock()
		return append([]time.Duration(nil), sleeps...)
	}
}

func waitForSleeps(t *testing.T, sleeps func() []time.Duration, n int) []time.Duration {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if got := sleeps(); len(got) >= n {
			return got
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("recorded %d backoffs, want %d", len(sleeps()), n)
	return nil
}

func TestEditorRestartsOnSshdsBackoff(t *testing.T) {
	e := newTestEditor(t)
	states := recordStates(e)
	sleeps := recordSleeps(e, 7)
	_, release := scriptedEditors(e, func(int) standInMode { return standInCrashes })
	superviseEditor(t, e, release)

	got := waitForSleeps(t, sleeps, 7)
	want := []time.Duration{
		1 * time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second,
		16 * time.Second, 30 * time.Second, 30 * time.Second,
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("backoffs = %v, want %v", got, want)
	}
	// A keeps-failing editor alternates failed with starting, never running.
	for i, status := range states() {
		wantState := contracts.EditorStateStarting
		if i%2 == 1 {
			wantState = contracts.EditorStateFailed
		}
		if status.State != wantState {
			t.Fatalf("poke %d = %q, want %q (all: %+v)", i, status.State, wantState, states())
		}
	}
}

func TestEditorBackoffResetsAfterARunThatCameUp(t *testing.T) {
	e := newTestEditor(t)
	sleeps := recordSleeps(e, 4)
	procs, release := scriptedEditors(e, func(n int) standInMode {
		if n == 2 {
			return standInServes
		}
		return standInCrashes
	})
	superviseEditor(t, e, release)

	for i := 0; i < 2; i++ {
		nextStandIn(t, procs)
	}
	up := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	up.exit()

	got := waitForSleeps(t, sleeps, 4)
	want := []time.Duration{1 * time.Second, 2 * time.Second, 1 * time.Second, 2 * time.Second}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("backoffs = %v, want %v", got, want)
	}
}

// A cancelled supervisor returns, and publishes no failure of its own: the pod is going away.
func TestEditorRunReturnsWhenCancelled(t *testing.T) {
	e := newTestEditor(t)
	_, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	stop := superviseEditor(t, e, release)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	stop()
	if got := e.Status().State; got != contracts.EditorStateRunning {
		t.Errorf("state = %q after cancel, want the last state left as it was", got)
	}
}

// -- the real process group --

// alive reports whether pid is a live process: present and not a zombie awaiting its reaper.
func alive(pid int) bool {
	raw, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return false
	}
	stat := string(raw)
	i := strings.LastIndex(stat, ") ")
	return i < 0 || i+2 >= len(stat) || stat[i+2] != 'Z'
}

// serve-web's server outlives a serve-web that exits: the reap ends what the process left in its
// group. A real shell stands in, leaving a background child as serve-web leaves its server.
func TestEditorReapEndsWhatItsProcessLeftBehind(t *testing.T) {
	pidFile := filepath.Join(t.TempDir(), "child.pid")
	p, err := startProcessGroup("sh", []string{"-c", `sleep 600 & echo $! > "$0"; exit 0`, pidFile}, os.Environ())
	if err != nil {
		t.Fatal(err)
	}
	go func() { _, _ = io.Copy(io.Discard, p.Output()) }()
	select {
	case <-p.Done():
	case <-time.After(5 * time.Second):
		t.Fatal("the shell did not exit")
	}
	raw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatal(err)
	}
	child, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = syscall.Kill(child, syscall.SIGKILL) })
	if !alive(child) {
		t.Fatal("the left-behind child is not running before the reap")
	}

	p.Reap()
	deadline := time.Now().Add(2 * time.Second)
	for alive(child) {
		if time.Now().After(deadline) {
			t.Fatalf("pid %d still runs after the reap", child)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestEditorReapOfAnEmptyGroupReturnsAtOnce(t *testing.T) {
	p, err := startProcessGroup("sh", []string{"-c", "exit 1"}, os.Environ())
	if err != nil {
		t.Fatal(err)
	}
	<-p.Done()
	start := time.Now()
	p.Reap()
	if took := time.Since(start); took > time.Second {
		t.Errorf("reap took %v with nothing left in the group", took)
	}
}
