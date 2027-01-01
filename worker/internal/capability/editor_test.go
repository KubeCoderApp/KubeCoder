package capability

import (
	"context"
	"crypto/sha1"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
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

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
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

// serveWebCookies are the two cookies `code serve-web` 1.151.0 set on every answer through its socket,
// a WebSocket's 101 included, with its own connection token off.
var serveWebCookies = []string{
	"vscode-secret-key-path=/code/probe/_vscode-cli/mint-key; SameSite=Strict; Path=/",
	"vscode-cli-secret-half=9oTWMP2F1YRiaAB6XPdqZ6-OEIE5UqJoD9MVhaNUAeY=; SameSite=Strict; HttpOnly; Max-Age=2592000; Path=/",
}

// standInPage is the body of the stand-in's page.
const standInPage = "<!DOCTYPE html><html><head><title>Visual Studio Code</title></head></html>\n"

// seenRequest is one request as it reached the stand-in.
type seenRequest struct {
	method     string
	requestURI string
	host       string
	header     http.Header
	body       string
}

// standInEditor stands in for `code serve-web` behind the editor's spawn seam, shaped from the real
// one probed in the dev container (code 1.151.0): it prints the licence banner, refuses to listen over
// a socket file an earlier run left and exits with serve-web's own line, and otherwise listens on the
// socket from its start and leaves the file behind when it exits. It serves HTTP and WebSockets on the
// socket as serve-web answered a page load and two upgrades through it: the two cookies, VS Code's
// framing headers and a policy naming the address it builds from X-Forwarded-Host, or else Host, on a
// page; a 101 carrying the same cookies and framing headers on an upgrade, after which it echoes what
// it is sent. It counts the bytes each connection brings, so a test sees what the supervisor sent the
// editor, and records every request it answers.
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
	conns    []net.Conn
	requests []seenRequest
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

// serve answers HTTP on the socket until the listener closes.
func (p *standInEditor) serve(ln *net.UnixListener) {
	_ = http.Serve(&countingListener{Listener: ln, p: p}, http.HandlerFunc(p.answer))
}

// countingListener counts what every connection the stand-in accepts brings and when it closes.
type countingListener struct {
	net.Listener
	p *standInEditor
}

func (l *countingListener) Accept() (net.Conn, error) {
	conn, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	l.p.mu.Lock()
	l.p.accepted++
	l.p.conns = append(l.p.conns, conn)
	l.p.mu.Unlock()
	return &countedConn{Conn: conn, p: l.p}, nil
}

type countedConn struct {
	net.Conn
	p    *standInEditor
	once sync.Once
}

func (c *countedConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	c.p.mu.Lock()
	c.p.received += n
	c.p.mu.Unlock()
	return n, err
}

func (c *countedConn) Close() error {
	c.once.Do(func() {
		c.p.mu.Lock()
		c.p.closed++
		c.p.mu.Unlock()
	})
	return c.Conn.Close()
}

// answer answers one request as serve-web answered it through its socket.
func (p *standInEditor) answer(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	p.mu.Lock()
	p.requests = append(p.requests, seenRequest{
		method: r.Method, requestURI: r.RequestURI, host: r.Host, header: r.Header.Clone(), body: string(body),
	})
	p.mu.Unlock()
	h := w.Header()
	for _, cookie := range serveWebCookies {
		h.Add("Set-Cookie", cookie)
	}
	if strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
		h.Add("Content-Security-Policy", "frame-ancestors 'self'")
		h.Set("X-Frame-Options", "SAMEORIGIN")
		p.upgrade(w, r)
		return
	}
	host := r.Header.Get("X-Forwarded-Host")
	if host == "" {
		host = r.Host
	}
	h.Add("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-eval' http://"+host+"; connect-src 'self' ws: wss: https:;")
	h.Add("Content-Security-Policy", "frame-ancestors 'self'")
	h.Set("X-Frame-Options", "SAMEORIGIN")
	h.Set("Content-Type", "text/html")
	w.WriteHeader(http.StatusOK)
	_, _ = io.WriteString(w, standInPage)
}

// upgrade switches to a WebSocket and echoes what it is sent until either end closes. The bytes
// after the 101 are passed as they are: the gate frames nothing, so neither does the stand-in.
func (p *standInEditor) upgrade(w http.ResponseWriter, r *http.Request) {
	conn, rw, err := http.NewResponseController(w).Hijack()
	if err != nil {
		return
	}
	defer conn.Close()
	accept := sha1.Sum([]byte(r.Header.Get("Sec-WebSocket-Key") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
	_, _ = fmt.Fprintf(rw, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n",
		base64.StdEncoding.EncodeToString(accept[:]))
	_ = w.Header().Write(rw)
	_, _ = rw.WriteString("\r\n")
	if rw.Flush() != nil {
		return
	}
	_, _ = io.Copy(conn, rw.Reader)
}

// seen returns the requests the stand-in has answered.
func (p *standInEditor) seen() []seenRequest {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]seenRequest(nil), p.requests...)
}

func (p *standInEditor) Output() io.Reader     { return p.out }
func (p *standInEditor) Done() <-chan struct{} { return p.done }
func (p *standInEditor) Reap() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.reaps++
}

func (p *standInEditor) say(line string) { _, _ = io.WriteString(p.w, line+"\n") }

// exit ends the stand-in: its socket stops listening (the file stays), every connection it holds
// closes, its output closes and it reads as exited. Idempotent.
func (p *standInEditor) exit() {
	p.once.Do(func() {
		p.mu.Lock()
		if p.ln != nil {
			_ = p.ln.Close()
		}
		for _, conn := range p.conns {
			_ = conn.Close()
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

// newTestEditor builds an Editor over a t.TempDir() work root, CLI data folder and socket, with its
// gate on a port of the kernel's choosing, no real sleeps and a short probe interval. Its launch
// folder is <work root>/proj.
func newTestEditor(t *testing.T) *Editor {
	t.Helper()
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		WorkRoot:   filepath.Join(root, "work"),
		Home:       filepath.Join(root, "home"),
		VscodeData: filepath.Join(root, "home", ".vscode-cli-data"),
	})
	for _, dir := range []string{cfg.LaunchCwd(), cfg.VscodeDataDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	cfg.EditorSocket = filepath.Join(root, "editor.sock")
	cfg.EditorGatePort = 0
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
	if got := e.Status(); got.State != contracts.EditorStateStarting || got.Opens != nil || got.Port != nil {
		t.Errorf("status = %+v, want starting with no opens and no port", got)
	}
	if token, ok := e.Token(); ok {
		t.Errorf("token = %q before the first start, want none", token)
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
	if got[0].Opens != nil || got[0].Port != nil {
		t.Errorf("a starting editor reports opens or a port: %+v", got[0])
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
	if status.Opens != nil || status.Port != nil {
		t.Errorf("a failed editor reports opens or a port: %+v", status)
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

// -- the gate --

// gateGet sends one request through the editor's published gate with the given token.
func gateGet(t *testing.T, port int, token string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/code/ns-proj-abc123/", port), nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(EditorTokenHeader, token)
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, res.Body)
	res.Body.Close()
	return res
}

// A running editor is published on its gate's port, which `/status` names; once the editor exits the
// gate is closed with it, and the editor reads failed.
func TestEditorPublishesItsGateWhileItRuns(t *testing.T) {
	e := newTestEditor(t)
	recordSleeps(e, 1)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)

	status := waitForEditorState(t, e, contracts.EditorStateRunning)
	if status.Port == nil || *status.Port == 0 {
		t.Fatalf("a running editor reports port %v, want its gate's", status.Port)
	}
	port := *status.Port
	token, ok := e.Token()
	if !ok {
		t.Fatal("a running editor has no token")
	}
	if res := gateGet(t, port, token); res.StatusCode != http.StatusOK {
		t.Errorf("through the gate with the token: %d, want the editor's 200", res.StatusCode)
	}
	if res := gateGet(t, port, "wrong"); res.StatusCode != http.StatusUnauthorized {
		t.Errorf("through the gate with a wrong token: %d, want 401", res.StatusCode)
	}
	seen := p.seen()
	if len(seen) != 1 {
		t.Fatalf("the editor saw %d requests, want the admitted one", len(seen))
	}
	if _, ok := seen[0].header[EditorTokenHeader]; ok {
		t.Errorf("the editor saw %s", EditorTokenHeader)
	}

	p.exit()
	waitForEditorState(t, e, contracts.EditorStateFailed)
	deadline := time.Now().Add(2 * time.Second)
	for {
		conn, err := net.Dial("tcp", fmt.Sprintf("127.0.0.1:%d", port))
		if err != nil {
			break
		}
		_ = conn.Close()
		if time.Now().After(deadline) {
			t.Fatal("the gate still listens after the editor exited")
		}
		time.Sleep(time.Millisecond)
	}
}

// A token that cannot be written leaves the editor unpublished and unstarted, reading failed, and
// retried on the backoff.
func TestEditorWhoseTokenCannotBeWrittenReadsFailedAndStartsNothing(t *testing.T) {
	e := newTestEditor(t)
	file := filepath.Join(t.TempDir(), "a-file")
	if err := os.WriteFile(file, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	e.cfg.VscodeDataDir = filepath.Join(file, ".vscode-cli-data")
	sleeps := recordSleeps(e, 3)
	var spawns, binds int
	var mu sync.Mutex
	e.spawn = func([]string, []string) (editorProc, error) {
		mu.Lock()
		spawns++
		mu.Unlock()
		return nil, errors.New("not reached")
	}
	listen := e.listen
	e.listen = func() (net.Listener, error) {
		mu.Lock()
		binds++
		mu.Unlock()
		return listen()
	}
	superviseEditor(t, e, func() {})

	waitForSleeps(t, sleeps, 3)
	if got := e.Status(); got.State != contracts.EditorStateFailed {
		t.Errorf("state = %q, want failed", got.State)
	}
	mu.Lock()
	defer mu.Unlock()
	if spawns != 0 || binds != 0 {
		t.Errorf("spawns %d, gate binds %d without a token, want none", spawns, binds)
	}
	if token, ok := e.Token(); ok {
		t.Errorf("token = %q, want none", token)
	}
}

// A port taken in the pod leaves the editor unstarted and reading failed; once the port is free the
// next start publishes it there.
func TestEditorWhoseGatePortIsTakenReadsFailedUntilItIsFree(t *testing.T) {
	e := newTestEditor(t)
	taken, err := net.Listen("tcp", "0.0.0.0:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = taken.Close() })
	e.cfg.EditorGatePort = taken.Addr().(*net.TCPAddr).Port
	states := recordStates(e)
	var spawnsWhileTaken int
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	spawn := e.spawn
	freed := make(chan struct{})
	e.spawn = func(a, env []string) (editorProc, error) {
		select {
		case <-freed:
		default:
			spawnsWhileTaken++
		}
		return spawn(a, env)
	}
	var once sync.Once
	e.sleep = func(ctx context.Context, _ time.Duration) bool {
		once.Do(func() {
			_ = taken.Close()
			close(freed)
		})
		return ctx.Err() == nil
	}
	superviseEditor(t, e, release)

	nextStandIn(t, procs)
	status := waitForEditorState(t, e, contracts.EditorStateRunning)
	if spawnsWhileTaken != 0 {
		t.Errorf("the editor started %d times while its port was taken", spawnsWhileTaken)
	}
	if got := states(); len(got) < 1 || got[0].State != contracts.EditorStateFailed {
		t.Errorf("poked states = %+v, want failed first", got)
	}
	if status.Port == nil || *status.Port != e.cfg.EditorGatePort {
		t.Errorf("port = %v, want %d", status.Port, e.cfg.EditorGatePort)
	}
}

// The token is made at the editor's first start in the environment, in its own CLI data folder, and
// every later start — the editor's own restart or a new pod's — reads the same one.
func TestEditorTokenIsKeptAcrossRestartsAndPods(t *testing.T) {
	e := newTestEditor(t)
	recordSleeps(e, 2)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	stop := superviseEditor(t, e, release)
	up := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	first, _ := e.Token()
	onDisk, err := os.ReadFile(e.cfg.EditorTokenPath())
	if err != nil {
		t.Fatal(err)
	}
	if string(onDisk) != first || filepath.Dir(e.cfg.EditorTokenPath()) != e.cfg.VscodeDataDir {
		t.Errorf("token = %q, its file %s holds %q", first, e.cfg.EditorTokenPath(), onDisk)
	}

	up.exit()
	nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	if token, _ := e.Token(); token != first {
		t.Errorf("token after the editor's restart = %q, want %q", token, first)
	}
	stop()

	pod := NewEditor(e.cfg)
	pod.sleep = e.sleep
	pod.probeInterval = time.Millisecond
	_, podRelease := scriptedEditors(pod, func(int) standInMode { return standInServes })
	superviseEditor(t, pod, podRelease)
	waitForEditorState(t, pod, contracts.EditorStateRunning)
	if token, _ := pod.Token(); token != first {
		t.Errorf("token in a new pod = %q, want %q", token, first)
	}
}

// The pod shares one process namespace, so the token is on no command line and in no environment the
// editor gets: the editor never holds it.
func TestEditorTokenIsOnNoCommandLine(t *testing.T) {
	e := newTestEditor(t)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	p := nextStandIn(t, procs)
	waitForEditorState(t, e, contracts.EditorStateRunning)
	token, _ := e.Token()
	for _, arg := range append(append([]string(nil), p.args...), p.env...) {
		if strings.Contains(arg, token) {
			t.Errorf("the editor's start carries the token: %q", arg)
		}
	}
}

// Nothing of the token is logged across the editor's start, an admitted request and a refused one.
func TestEditorSupervisionLogsNothingOfTheToken(t *testing.T) {
	logs := captureEditorLogs(t)
	e := newTestEditor(t)
	procs, release := scriptedEditors(e, func(int) standInMode { return standInServes })
	superviseEditor(t, e, release)
	nextStandIn(t, procs)
	status := waitForEditorState(t, e, contracts.EditorStateRunning)
	token, _ := e.Token()
	gateGet(t, *status.Port, token)
	gateGet(t, *status.Port, "wrong")

	out := logs.String()
	if strings.Contains(out, token) {
		t.Errorf("the log carries the token:\n%s", out)
	}
	if !strings.Contains(out, "made the editor's token") || !strings.Contains(out, "the editor's gate is serving") {
		t.Errorf("the log is missing the token's making or the gate's start:\n%s", out)
	}
}
