package capability

import (
	"bufio"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/fsutil"
	"github.com/pvginkel/KubeCoder/worker/internal/vscodeext"
)

// Parsed from the CLI's stdout.
var (
	deviceURIRe = regexp.MustCompile(`(https://\S*github\.com/login/device)`)
	userCodeRe  = regexp.MustCompile(`\b([A-Z0-9]{4}-[A-Z0-9]{4})\b`)
	// tunnelUpRe keys the "tunnel is up" signal on the real `code tunnel` v1.125.1 banner line
	// `  ➜  Tunnel:   <name>` (D088). It carries the tunnel name and NO URL, so the active
	// signal never scrapes the web URL. The web `  ➜  Open:  https://vscode.dev/...` line is
	// ignored — the worker builds its own deep link from the tunnel name + the workspace rule.
	tunnelUpRe = regexp.MustCompile(`^\s*➜\s+Tunnel:\s+(\S+)\s*$`)
)

// authTokenFile is the account login credential (the ONLY file the shared-auth seed/writeback
// moves). serversSubdir is the version-keyed server tree under the per-pod data-dir root that
// the retention step redirects onto the shared home (D088). The CLI's tunnel-state file
// (code_tunnel.json) and its tunnel lock stay per-pod and are never seeded or written back
// (D088), so the worker never names them here.
const (
	authTokenFile = "token.json"
	serversSubdir = "servers"
)

// startupWaitSeconds is how long start() watches for an immediate login prompt or URL.
const startupWaitSeconds = 4.0

// tunnelProc is an abstract handle over the spawned `code tunnel` process so the start()
// decision logic is testable without spawning a real process.
type tunnelProc interface {
	// Stdout returns the merged stdout/stderr stream the reader parses.
	Stdout() io.Reader
	// Running reports whether the process is still alive.
	Running() bool
	// Terminate sends SIGTERM (graceful stop).
	Terminate() error
	// Kill force-kills the process.
	Kill() error
	// Wait waits up to timeout for exit, returning false on timeout.
	Wait(timeout time.Duration) bool
}

// spawner starts the tunnel process. It is injectable so tests never spawn a real CLI.
type spawner func(name string, env []string) (tunnelProc, error)

// tunnelClock abstracts monotonic time + sleep for the settle/poll loop.
type tunnelClock interface {
	monotonic() float64
	sleep(seconds float64)
}

type realTunnelClock struct{ start time.Time }

func (c *realTunnelClock) monotonic() float64 { return time.Since(c.start).Seconds() }
func (c *realTunnelClock) sleep(seconds float64) {
	time.Sleep(time.Duration(seconds * float64(time.Second)))
}

// CodeTunnel wraps the VS Code CLI `code tunnel`. Auth is a single device login: the worker
// runs the CLI against a per-pod writable copy seeded from a shared persisted dir in the
// env's ZFS home, writing the first login back so every subsequent env starts active.
type CodeTunnel struct {
	cfg    *config.Config
	mu     sync.Mutex
	status contracts.TunnelStatus
	proc   tunnelProc

	// vsixReady is true only when the embedded extension vsix was ACTUALLY written to
	// vscodeext.VsixPath by the current Start() (the materialise WRITE result, not the
	// compile-time embed presence), so osSpawn never hands `code tunnel` an --install-extension
	// path for a file that does not exist. It is written by Start() right before t.spawn and read
	// by osSpawn synchronously on the SAME goroutine within that same Start() call, so it needs no
	// mutex — do NOT add one.
	vsixReady bool

	// seams (overridable in tests)
	spawn    spawner
	newClock func() tunnelClock
}

// NewCodeTunnel builds a CodeTunnel for the given config wired to the production seams.
func NewCodeTunnel(cfg *config.Config) *CodeTunnel {
	t := &CodeTunnel{
		cfg:      cfg,
		status:   contracts.TunnelStatus{State: contracts.TunnelStateInactive},
		newClock: func() tunnelClock { return &realTunnelClock{start: time.Now()} },
	}
	t.spawn = t.osSpawn
	return t
}

// Enabled reports whether the env carries a code-tunnel capability.
func (t *CodeTunnel) Enabled() bool { return t.cfg.Env.CodeTunnel != nil }

// TunnelName returns the controller-provided tunnel name VERBATIM (card #28 — no length
// logic). Returns "" when the capability is disabled.
func (t *CodeTunnel) TunnelName() string {
	if t.cfg.Env.CodeTunnel == nil {
		return ""
	}
	return t.cfg.Env.CodeTunnel.TunnelName
}

// Status returns the current tunnel status under the lock.
func (t *CodeTunnel) Status() contracts.TunnelStatus {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.status
}

func (t *CodeTunnel) set(status contracts.TunnelStatus) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.status = status
}

// -- shared-identity seeding (D042, narrowed to auth-only by D088) --

// seedFromShared copies ONLY the account login credential (token.json) from the shared dir into
// the per-pod data dir at tunnel start, so a freshly created env skips device login. It never
// imports code_tunnel.json or the tunnel lock — each env keeps (or freshly creates) its own
// tunnel id, so two concurrently running envs obtain distinct ids (D088 / #65).
func (t *CodeTunnel) seedFromShared() {
	data, shared := t.cfg.VscodeDataDir, t.cfg.VscodeSharedDir()
	if data == "" || shared == "" {
		return
	}
	_ = os.MkdirAll(data, 0o755)
	src := filepath.Join(shared, authTokenFile)
	if !fileExists(src) {
		return
	}
	if err := fsutil.CopyFile(src, filepath.Join(data, authTokenFile), nil); err != nil {
		slog.Error("seed tunnel auth failed", "error", err)
		return
	}
	slog.Info("seeded tunnel auth from shared dir")
}

// writebackToShared copies ONLY the account login credential (token.json) from the per-pod data
// dir back to the shared dir on reaching active, so other env pods reuse the login. It never
// writes back code_tunnel.json or the tunnel lock (D088 / #65).
func (t *CodeTunnel) writebackToShared() {
	data, shared := t.cfg.VscodeDataDir, t.cfg.VscodeSharedDir()
	if data == "" || shared == "" {
		return
	}
	src := filepath.Join(data, authTokenFile)
	if !fileExists(src) {
		return
	}
	_ = os.MkdirAll(shared, 0o755)
	if err := fsutil.CopyFile(src, filepath.Join(shared, authTokenFile), nil); err != nil {
		slog.Error("writeback tunnel auth failed", "error", err)
		return
	}
	slog.Info("wrote tunnel auth back to shared dir")
}

// RetainServer redirects the per-pod CLI data dir's version-keyed `servers` subdir onto the
// dedicated persistent shared-home dir (config.VscodeServerDirname) via a symlink, so the
// downloaded VS Code Remote server survives pod restarts (D088 / #62, refines D061). It runs
// during bring-up before the tunnel starts. Only the `servers` tree moves to the shared home;
// the mutable per-pod tunnel state (code_tunnel.json, the lock, token.json, agent-host-token —
// all data-dir-root files) stays on the per-pod overlay. The shared target is version-keyed by
// the CLI itself (Stable-<commit> subdirs), so read-mostly cross-env sharing is safe. Idempotent
// and tolerant of an already-present persisted server: it creates the shared target if missing
// (never wiping it) and points the per-pod `servers` link at it, leaving existing contents intact.
func (t *CodeTunnel) RetainServer() error {
	data, target := t.cfg.VscodeDataDir, t.cfg.VscodeServerDir()
	if data == "" || target == "" {
		return nil
	}
	if err := os.MkdirAll(target, 0o755); err != nil {
		return err
	}
	if err := os.MkdirAll(data, 0o755); err != nil {
		return err
	}
	link := filepath.Join(data, serversSubdir)

	// Already the right symlink → idempotent no-op.
	if dest, err := os.Readlink(link); err == nil && dest == target {
		return nil
	}
	// Anything else occupying the path (a stale link or a leftover dir) is removed so the link
	// can be (re)created; the shared target — the real server contents — is never touched.
	if _, err := os.Lstat(link); err == nil {
		if err := os.RemoveAll(link); err != nil {
			return err
		}
	}
	if err := os.Symlink(target, link); err != nil {
		return err
	}
	slog.Info("redirected VS Code server to shared home", "target", target)
	return nil
}

// materialize is the vsix write seam (tests override it to force a write failure and assert the
// argv then OMITS --install-extension). Production wires vscodeext.Materialize.
var materialize = vscodeext.Materialize

// materializeExtension writes the embedded session-restore vsix to its on-disk path so the
// `--install-extension` argv (built by tunnelArgs from the same vscodeext.VsixPath) finds it. It
// runs inside Start() — the single funnel both tunnel-spawn entry points reach (the autoStart
// setup step and the API path) — before t.spawn, so every path that builds the install argv has
// just written the same file. Idempotent across Start() re-entries: the re-entry guard
// short-circuits a live tunnel, and a dead-and-restart simply rewrites identical bytes.
//
// It returns ok=true ONLY when the vsix was actually WRITTEN to disk this call — that result, not
// the compile-time embed presence, gates the argv (Start stores it in t.vsixReady). When no real
// vsix is embedded it logs a loud warning; a genuine write failure is logged and swallowed so the
// tunnel still starts (degraded: no extension). Both non-write cases return false so osSpawn omits
// the flag rather than pointing --install-extension at a file that was never written.
func (t *CodeTunnel) materializeExtension() bool {
	ok, err := materialize()
	switch {
	case err != nil:
		slog.Error("failed to materialize extension vsix", "error", err, "path", vscodeext.VsixPath)
		return false
	case !ok:
		slog.Warn("no extension vsix embedded; skipping --install-extension — run scripts/package-extension.sh")
		return false
	default:
		slog.Info("materialized extension vsix", "path", vscodeext.VsixPath)
		return true
	}
}

// -- process management --

func (t *CodeTunnel) tunnelEnv() []string {
	env := os.Environ()
	if t.cfg.VscodeDataDir != "" {
		env = append(env, "VSCODE_CLI_DATA_DIR="+t.cfg.VscodeDataDir)
	}
	env = append(env, "VSCODE_CLI_USE_FILE_KEYCHAIN=1", "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT=1")
	return env
}

// getProc/setProc guard the t.proc field against the Go memory model — it is written by
// Start()/Stop() and read by running()/Stop() from concurrent HTTP handlers. The lock is held
// ONLY around the bare field access; never across set()/Status()/spawn/Wait/Terminate/Kill or a
// sleep, since t.mu is non-reentrant.
func (t *CodeTunnel) getProc() tunnelProc {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.proc
}

func (t *CodeTunnel) setProc(p tunnelProc) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.proc = p
}

func (t *CodeTunnel) running() bool {
	proc := t.getProc()
	return proc != nil && proc.Running()
}

// Start seeds the per-pod data dir, spawns the tunnel, and watches for an immediate login
// prompt or URL before answering. A re-entry guard returns the current status without
// spawning a second process when one is already alive.
func (t *CodeTunnel) Start() contracts.TunnelStatus {
	if t.running() {
		return t.Status()
	}

	t.seedFromShared()
	// Capture the WRITE result and gate the argv on it (read synchronously by osSpawn on this same
	// goroutine within this Start() call — no mutex; see the vsixReady field comment).
	t.vsixReady = t.materializeExtension()
	name := t.TunnelName()
	slog.Info("starting tunnel", "name", name)
	proc, err := t.spawn(name, t.tunnelEnv())
	if err != nil {
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateInactive})
		slog.Error("tunnel spawn failed", "error", err)
		return t.Status()
	}
	t.setProc(proc)
	t.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})
	go t.readOutput(proc)

	// Give it a moment to surface an immediate login prompt or URL before answering.
	clk := t.newClock()
	deadline := clk.monotonic() + startupWaitSeconds
	for clk.monotonic() < deadline {
		state := t.Status().State
		if state == contracts.TunnelStateActive || state == contracts.TunnelStateLoginRequired {
			break
		}
		clk.sleep(0.1)
	}
	return t.Status()
}

func (t *CodeTunnel) readOutput(proc tunnelProc) {
	reader := bufio.NewReader(proc.Stdout())
	for {
		raw, err := reader.ReadString('\n')
		if raw != "" {
			line := strings.TrimRight(raw, " \t\r\n")
			if line != "" {
				slog.Info("tunnel output", "line", line)
				t.handleLine(line)
			}
		}
		if err != nil {
			break
		}
	}
	// process exited
	if t.Status().State != contracts.TunnelStateInactive {
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateInactive})
	}
	slog.Info("tunnel process exited")
}

func (t *CodeTunnel) handleLine(line string) {
	// The `  ➜  Tunnel:   <name>` banner line means the tunnel registered (D088): build the
	// deep link independently from the tunnel name + the workspace rule — NEVER from the web URL.
	if tunnelUpRe.MatchString(line) {
		url := t.deepLink()
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})
		// Persist auth to the shared identity dir whenever we reach active (the token may
		// have just been obtained or refreshed), so other env pods reuse it.
		t.writebackToShared()
		return
	}

	uri := deviceURIRe.FindStringSubmatch(line)
	code := userCodeRe.FindStringSubmatch(line)
	if uri != nil && code != nil {
		verificationURI := uri[1]
		userCode := code[1]
		t.set(contracts.TunnelStatus{
			State:           contracts.TunnelStateLoginRequired,
			VerificationUri: &verificationURI,
			UserCode:        &userCode,
		})
	}
}

// deepLink builds the VS Code deep link the worker reports as the tunnel `url` (D088 / #63):
// vscode://vscode-remote/tunnel+<tunnel-name>/<path>, where <path> is rooted at the RELATIVE form
// of the env working dir (work/<project>) and follows the single-workspace-else-folder rule —
// when EXACTLY ONE .code-workspace file sits in the root of the project folder the path points at
// that file, otherwise (zero or two-plus) it points at the folder.
func (t *CodeTunnel) deepLink() string {
	// The path is rooted at the RELATIVE form <work-root-basename>/<project> (e.g. work/proj for
	// the production /work/proj working dir), matching the operator-confirmed example — NOT an
	// absolute filesystem path. The workspace scan runs against the absolute working dir.
	cwd := t.cfg.LaunchCwd()
	rel := filepath.Join(filepath.Base(t.cfg.WorkRoot), t.cfg.Env.Cwd)
	path := rel
	if ws := singleWorkspaceFile(cwd); ws != "" {
		path = filepath.Join(rel, ws)
	}
	return "vscode://vscode-remote/tunnel+" + t.TunnelName() + "/" + path
}

// singleWorkspaceFile returns the lone *.code-workspace filename in dir's root, or "" when there
// are zero or two-or-more such files (the else-folder cases).
func singleWorkspaceFile(dir string) string {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return ""
	}
	var found string
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".code-workspace") {
			continue
		}
		if found != "" {
			return "" // two-or-more → folder
		}
		found = e.Name()
	}
	return found
}

// Stop terminates the tunnel process (kill after 5s) and returns to inactive. Idempotent.
func (t *CodeTunnel) Stop() {
	proc := t.getProc()
	if proc != nil && proc.Running() {
		_ = proc.Terminate()
		if !proc.Wait(5 * time.Second) {
			_ = proc.Kill()
		}
	}
	t.setProc(nil)
	t.set(contracts.TunnelStatus{State: contracts.TunnelStateInactive})
}

// osProc adapts an *exec.Cmd to tunnelProc.
type osProc struct {
	cmd    *exec.Cmd
	stdout io.Reader
	done   chan struct{}
}

func (p *osProc) Stdout() io.Reader { return p.stdout }
func (p *osProc) Running() bool {
	select {
	case <-p.done:
		return false
	default:
		return true
	}
}
func (p *osProc) Terminate() error { return p.cmd.Process.Signal(syscall.SIGTERM) }
func (p *osProc) Kill() error      { return p.cmd.Process.Kill() }
func (p *osProc) Wait(timeout time.Duration) bool {
	select {
	case <-p.done:
		return true
	case <-time.After(timeout):
		return false
	}
}

// tunnelArgs builds the `code tunnel` argv. It appends `--install-extension <vsixPath>` IFF ok
// (a real vsix was materialised to vsixPath); when ok is false it omits the flag so `code tunnel`
// is never handed a missing/empty path. Pure so the install-flag behaviour is unit-tested
// directly — the spawner seam's func(name, env) signature never receives the argv, so this is the
// only place the LOCKED `--install-extension` assertion is testable.
func tunnelArgs(name, vsixPath string, ok bool) []string {
	args := []string{"tunnel", "--name", name, "--accept-server-license-terms"}
	if ok {
		args = append(args, "--install-extension", vsixPath)
	}
	return args
}

func (t *CodeTunnel) osSpawn(name string, env []string) (tunnelProc, error) {
	// Gate --install-extension on the actual materialise WRITE (t.vsixReady), not the compile-time
	// embed presence, so the flag never points at a path the write failed to produce.
	cmd := exec.Command("code", tunnelArgs(name, vscodeext.VsixPath, t.vsixReady)...)
	cmd.Env = env
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	cmd.Stderr = cmd.Stdout // merge stderr into stdout
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &osProc{cmd: cmd, stdout: stdout, done: make(chan struct{})}
	go func() {
		_ = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}

// fileExists reports whether path exists as a regular (non-directory) file.
func fileExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular()
}
