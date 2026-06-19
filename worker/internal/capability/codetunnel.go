package capability

import (
	"bufio"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/fsutil"
)

// Parsed from the CLI's stdout. Carried over verbatim from the Python implementation.
var (
	deviceURIRe = regexp.MustCompile(`(https://\S*github\.com/login/device)`)
	userCodeRe  = regexp.MustCompile(`\b([A-Z0-9]{4}-[A-Z0-9]{4})\b`)
	tunnelURLRe = regexp.MustCompile(`(https://vscode\.dev/tunnel/\S+)`)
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

// -- shared-identity seeding (D042) --

func (t *CodeTunnel) seedFromShared() {
	data, shared := t.cfg.VscodeDataDir, t.cfg.VscodeSharedDir()
	if data == "" || shared == "" {
		return
	}
	_ = os.MkdirAll(data, 0o755)
	if dirNonEmpty(shared) {
		if err := fsutil.MirrorDir(shared, data); err != nil {
			slog.Error("seed tunnel data dir failed", "error", err)
			return
		}
		slog.Info("seeded tunnel data dir from shared auth")
	}
}

func (t *CodeTunnel) writebackToShared() {
	data, shared := t.cfg.VscodeDataDir, t.cfg.VscodeSharedDir()
	if data == "" || shared == "" || !isDir(data) {
		return
	}
	_ = os.MkdirAll(shared, 0o755)
	if err := fsutil.MirrorDir(data, shared); err != nil {
		slog.Error("writeback tunnel auth failed", "error", err)
		return
	}
	slog.Info("wrote tunnel auth back to shared dir")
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
	if m := tunnelURLRe.FindStringSubmatch(line); m != nil {
		url := m[1]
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

func (t *CodeTunnel) osSpawn(name string, env []string) (tunnelProc, error) {
	cmd := exec.Command("code", "tunnel", "--name", name, "--accept-server-license-terms")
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

func dirNonEmpty(path string) bool {
	entries, err := os.ReadDir(path)
	return err == nil && len(entries) > 0
}

func isDir(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}
