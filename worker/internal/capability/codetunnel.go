// Package capability holds the worker's capability handlers: the code-tunnel state machine,
// the sshd supervisor and the web editor's supervisor.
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

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/vscodeext"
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

// authTokenFile is the account login credential — the ONLY file shared across envs (D110): the
// per-pod data dir's token.json is an absolute symlink into the shared home, so only the login is
// shared; the tunnel identity, lock, and host-token stay per-pod. serversSubdir is the version-keyed
// server tree under the per-pod data-dir root that the retention step redirects onto the env's own
// persistent server dir (D088). The CLI's tunnel-state file (code_tunnel.json) and its tunnel lock
// stay per-pod and are never shared (D088 / #65), so the worker never names them here.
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

// CodeTunnel wraps the VS Code CLI `code tunnel`. Auth is a single device login held once in the
// shared ZFS home and REFERENCED by every env (D110): at start the worker symlinks the per-pod data
// dir's token.json onto the shared-home login, so a refresh by any env is the login all envs see and
// no env can resurrect a stale copy. Only the login is shared; the tunnel identity, lock, and
// host-token stay per-pod.
type CodeTunnel struct {
	cfg *config.Config
	// opMu serializes the Start/Stop OPERATIONS (running-check -> spawn -> setProc -> set(starting) ->
	// start-reader for Start; the terminate/wait/kill sequence for Stop) so two overlapping Starts
	// cannot both spawn `code tunnel` or orphan the first process, and a Stop cannot interleave with a
	// Start's spawn. It is DISTINCT from t.mu (the short field guard). Lock order is always opMu -> mu
	// (mu never acquires opMu), so there is no deadlock; opMu is RELEASED before Start's passive ~4s
	// poll so a concurrent Stop is not blocked the full window.
	opMu   sync.Mutex
	mu     sync.Mutex
	status contracts.TunnelStatus
	proc   tunnelProc

	// vsixPath/vsixPresent are the resolved image-shipped extension vsix (../share/extension.vsix,
	// sibling of the worker executable) and whether that read-only file actually exists. They are
	// resolved by the current Start() so osSpawn never hands `code tunnel` an --install-extension
	// path for a file that does not exist. They are written by Start() right before t.spawn and read
	// by osSpawn synchronously on the SAME goroutine within that same Start() call, so they need no
	// mutex — do NOT add one.
	vsixPath    string
	vsixPresent bool

	// seams (overridable in tests)
	spawn    spawner
	newClock func() tunnelClock

	// statusSignal is the worker-status freshness poke (status-changed) fired from inside set() — the
	// tunnel half of the whole-/status signal (D126). Coupling it to the sole status writer means every
	// transition (start / login-required / active / process-exit / stop / spawn-fail) pokes the
	// controller without a separate call at each site. It defaults to a no-op so NewCodeTunnel's
	// signature stays stable and every existing call site keeps compiling; main.go wires the shared
	// closure via SetStatusSignal; in-package tests set it directly. Firing under t.mu is safe
	// (hub.Forward takes only the hub's own lock and never re-enters the tunnel), including from the
	// readOutput goroutine.
	statusSignal func()
}

// NewCodeTunnel builds a CodeTunnel for the given config wired to the production seams.
func NewCodeTunnel(cfg *config.Config) *CodeTunnel {
	t := &CodeTunnel{
		cfg:          cfg,
		status:       contracts.TunnelStatus{State: contracts.TunnelStateInactive},
		newClock:     func() tunnelClock { return &realTunnelClock{start: time.Now()} },
		statusSignal: func() {},
	}
	t.spawn = t.osSpawn
	return t
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewCodeTunnel). NewCodeTunnel's signature stays stable; this is the production-only setter
// (in-package tests set the field directly).
func (t *CodeTunnel) SetStatusSignal(signal func()) {
	t.statusSignal = signal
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
	// Fire the freshness poke AFTER the status is set, under t.mu, so a re-reading controller always
	// observes the just-set transition (WK-08). Best-effort + non-blocking, so firing under the lock
	// (including from the readOutput goroutine) never stalls the tunnel.
	t.statusSignal()
}

// setIfCurrent writes status ONLY while proc is still the current process (t.proc == proc), so a
// stale/crashed process's reader can never clobber a newer process's status (WK-05). The identity
// check and the write are one atomic critical section under t.mu, so no swap (a Start's setProc or a
// Stop's setProc(nil)) can slip between them. It is the sole write path for readOutput's
// EOF-flip and handleLine's active/login sets (the async status reader). On a mismatch it is a no-op.
func (t *CodeTunnel) setIfCurrent(proc tunnelProc, status contracts.TunnelStatus) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.proc != proc {
		return
	}
	t.status = status
	t.statusSignal()
}

// -- shared-identity linking (D042, narrowed to auth-only by D088, by-reference by D110) --

// linkSharedAuth references the single shared-home account login from the per-pod data dir by
// creating an ABSOLUTE symlink <data>/token.json -> <shared>/token.json at tunnel start (D110). Only
// the login is shared this way; code_tunnel.json and the tunnel lock stay per-pod, so two
// concurrently running envs obtain distinct tunnel ids (D088 / #65). A token refresh by any env is
// the login every env sees, and no env can resurrect a stale copy — there is no copy-back step. On
// the first-ever login the shared token.json does not exist yet, so the link is intentionally
// DANGLING; the CLI's in-place device-login write lands through it into the shared home (D2.3 /
// WK-05). It mirrors RetainServer's idempotent occupant-removal exactly: a Readlink==target no-op
// (so the shared login is NEVER removed), else an Lstat+RemoveAll of the per-pod occupant (a stale
// regular file OR a stale link), then Symlink. Best-effort like the prior seed: a Symlink error is
// logged and returned but bring-up tolerates it.
func (t *CodeTunnel) linkSharedAuth() error {
	data, shared := t.cfg.VscodeDataDir, t.cfg.VscodeSharedDir()
	if data == "" || shared == "" {
		return nil
	}
	if err := os.MkdirAll(shared, 0o755); err != nil {
		return err
	}
	if err := os.MkdirAll(data, 0o755); err != nil {
		return err
	}
	link := filepath.Join(data, authTokenFile)
	target := filepath.Join(shared, authTokenFile)

	// Already the right symlink → idempotent no-op (the shared login is never touched).
	if dest, err := os.Readlink(link); err == nil && dest == target {
		return nil
	}
	// Anything else occupying the path (a pre-existing regular file or a stale link) is removed so
	// the link can be (re)created; the shared target — the real login — is never touched.
	if _, err := os.Lstat(link); err == nil {
		if err := os.RemoveAll(link); err != nil {
			return err
		}
	}
	if err := os.Symlink(target, link); err != nil {
		slog.Error("link tunnel auth to shared dir failed", "error", err)
		return err
	}
	slog.Info("linked tunnel auth to shared dir", "target", target)
	return nil
}

// RetainServer redirects the per-pod CLI data dir's version-keyed `servers` subdir onto the
// dedicated persistent dir (config.VscodeServerDirname) via a symlink, so the downloaded VS Code
// Remote server survives pod restarts (D088 / #62, refines D061). It runs during bring-up before
// the tunnel starts. Only the `servers` tree moves to the retention dir; the mutable per-pod
// tunnel state (code_tunnel.json, the lock, token.json, agent-host-token — all data-dir-root
// files) stays on the per-pod overlay. The retention dir joins onto the home path but is NOT
// shared with any other env: the controller mounts it as a per-env persistent overlay, so this
// env's server tree is nobody else's blast radius. Idempotent and tolerant of an already-present
// persisted server: it creates the target if missing (never wiping it) and points the per-pod
// `servers` link at it, leaving existing contents intact.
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
	// can be (re)created; the retention target — the real server contents — is never touched.
	if _, err := os.Lstat(link); err == nil {
		if err := os.RemoveAll(link); err != nil {
			return err
		}
	}
	if err := os.Symlink(target, link); err != nil {
		return err
	}
	slog.Info("redirected VS Code server to the persistent server dir", "target", target)
	return nil
}

// resolveVsix is the vsix resolver seam (tests override it to force the present/absent branch and
// assert the argv then includes/OMITS --install-extension). Production wires vscodeext.VsixPath,
// which locates the image-shipped vsix relative to the worker executable and reports its presence.
var resolveVsix = vscodeext.VsixPath

// -- process management --

// cliEnv is the environment the VS Code CLI runs under, the tunnel's and the web editor's alike: the
// worker's own, so the servers they start hand their terminals, tasks and extensions the toolchain
// PATH, GH_TOKEN and KUBECODER_*, plus the per-pod CLI data dir.
func cliEnv(cfg *config.Config) []string {
	env := os.Environ()
	if cfg.VscodeDataDir != "" {
		env = append(env, "VSCODE_CLI_DATA_DIR="+cfg.VscodeDataDir)
	}
	env = append(env, "VSCODE_CLI_USE_FILE_KEYCHAIN=1", "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT=1")
	return env
}

// tunnelLockGlob matches the VS Code CLI's tunnel lockfile in the per-pod data dir. The CLI writes
// it as `tunnel-{quality}.lock` beside code_tunnel.json (LauncherPaths::tunnel_lockfile; quality is
// "stable" for the stable channel the image fetches), so the worker never names a fixed instance and
// clears by glob — robust across the {quality} token the CLI channel/version drifts across. The glob
// cannot match code_tunnel.json (prefix `tunnel-` vs `code_tunnel`, extension `.lock` vs `.json`),
// the host-token, or the sibling `forwarding-*.lock` / `agent-host-*.lock` files (distinct prefixes).
const tunnelLockGlob = "tunnel-*.lock"

// clearStaleLock removes the CLI's persisted tunnel lock from the per-pod data dir before `code
// tunnel` spawns (B2). The lock references a socket in an ephemeral /tmp emptyDir, so once the data
// dir persists across pod restarts a surviving lock is stale by construction — the same state a crash
// leaves on any machine, which `code tunnel` already tolerates; deleting it is the belt-and-suspenders
// guarantee. Only the lock is cleared: code_tunnel.json and the host-token persist untouched (the glob
// cannot match them). A missing lock is a no-op (fresh env / first start). Best-effort: a remove error
// is logged and swallowed so it never blocks bring-up.
func (t *CodeTunnel) clearStaleLock() {
	data := t.cfg.VscodeDataDir
	if data == "" {
		return
	}
	// filepath.Glob errors only on a malformed pattern (tunnelLockGlob is a constant literal), and a
	// missing dir yields no matches — so the fresh-env no-op falls straight out of the empty range.
	matches, _ := filepath.Glob(filepath.Join(data, tunnelLockGlob))
	for _, m := range matches {
		if err := os.Remove(m); err != nil {
			slog.Warn("remove stale tunnel lock failed", "path", m, "error", err)
			continue
		}
		slog.Info("removed stale tunnel lock", "path", m)
	}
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

// Start links the per-pod login onto the shared-home token, spawns the tunnel, and watches for an
// immediate login prompt or URL before answering. startProc serializes the running-check -> spawn ->
// setProc -> set(starting) -> start-reader sequence under opMu (a re-entry guard returns the current
// status without spawning a second process when one is already alive; a spawn failure returns
// inactive), then releases opMu BEFORE the passive poll so a concurrent Stop is not blocked ~4s.
func (t *CodeTunnel) Start() contracts.TunnelStatus {
	if !t.startProc() {
		return t.Status()
	}

	// Give it a moment to surface an immediate login prompt or URL before answering. opMu is already
	// released (by startProc's defer), so an overlapping Stop can proceed during this window.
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

// startProc runs the serialized spawn sequence under opMu and reports whether a NEW process was
// started (true) or the call short-circuited (false: already running, or the spawn failed). Both
// false returns funnel to Start's `return t.Status()`, matching today's semantics (guard returns the
// current status; spawn-fail returns the just-set inactive). opMu is held across running-check ->
// linkSharedAuth -> resolveVsix -> spawn -> setProc -> set(starting) -> start-reader and released on
// return (before Start's poll), so two overlapping Starts cannot both spawn and the reader is started
// for the process that setProc just recorded.
func (t *CodeTunnel) startProc() bool {
	t.opMu.Lock()
	defer t.opMu.Unlock()

	if t.running() {
		return false
	}

	if err := t.linkSharedAuth(); err != nil {
		slog.Error("link tunnel auth failed; continuing", "error", err)
	}
	// Clear the stale tunnel lock persisted across a pod restart BEFORE spawning `code tunnel` (B2):
	// its /tmp socket is gone, so the lock is stale by construction. Only the lock is removed.
	t.clearStaleLock()
	// Resolve the image-shipped extension vsix and gate the argv on its presence (read synchronously
	// by osSpawn on this same goroutine within this call — no mutex; see the vsixPath/vsixPresent
	// field comment). No runtime write — the vsix rides read-only in the image.
	t.vsixPath, t.vsixPresent = resolveVsix()
	if t.vsixPresent {
		slog.Info("found extension vsix", "path", t.vsixPath)
	} else {
		slog.Warn("no extension vsix found; skipping --install-extension — run scripts/package-extension.sh")
	}
	name := t.TunnelName()
	slog.Info("starting tunnel", "name", name)
	proc, err := t.spawn(name, cliEnv(t.cfg))
	if err != nil {
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateInactive})
		slog.Error("tunnel spawn failed", "error", err)
		return false
	}
	t.setProc(proc)
	t.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})
	go t.readOutput(proc)
	return true
}

// readOutput parses proc's merged stdout and drives the tunnel status, but ONLY while proc is still
// the current process (all its writes go through setIfCurrent(proc, …)), so a stale/crashed process's
// reader can never clobber a newer process's status (WK-05). On EOF (process exit) it flips to
// inactive iff proc is still current; a Stop that already swapped proc to nil makes the flip a no-op.
func (t *CodeTunnel) readOutput(proc tunnelProc) {
	reader := bufio.NewReader(proc.Stdout())
	for {
		raw, err := reader.ReadString('\n')
		if raw != "" {
			line := strings.TrimRight(raw, " \t\r\n")
			if line != "" {
				slog.Info("tunnel output", "line", line)
				t.handleLine(proc, line)
			}
		}
		if err != nil {
			break
		}
	}
	// process exited: flip to inactive only if this is still the current process (identity-gated).
	t.setIfCurrent(proc, contracts.TunnelStatus{State: contracts.TunnelStateInactive})
	slog.Info("tunnel process exited")
}

func (t *CodeTunnel) handleLine(proc tunnelProc, line string) {
	// The `  ➜  Tunnel:   <name>` banner line means the tunnel registered (D088): build the
	// deep link independently from the tunnel name + the workspace rule — NEVER from the web URL.
	// Routed through setIfCurrent so a stale reader's banner never clobbers a successor (WK-05).
	if tunnelUpRe.MatchString(line) {
		url := t.deepLink()
		t.setIfCurrent(proc, contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})
		return
	}

	uri := deviceURIRe.FindStringSubmatch(line)
	code := userCodeRe.FindStringSubmatch(line)
	if uri != nil && code != nil {
		verificationURI := uri[1]
		userCode := code[1]
		t.setIfCurrent(proc, contracts.TunnelStatus{
			State:           contracts.TunnelStateLoginRequired,
			VerificationUri: &verificationURI,
			UserCode:        &userCode,
		})
	}
}

// deepLink builds the VS Code deep link the worker reports as the tunnel `url` (D088 / #63):
// vscode://vscode-remote/tunnel+<tunnel-name>/<path>?windowId=_blank, where <path> is rooted at
// the RELATIVE form of the env working dir (work/<project>) and follows the
// single-workspace-else-folder rule — when EXACTLY ONE .code-workspace file sits in the root of the
// project folder the path points at that file, otherwise (zero or two-plus) it points at the
// folder. windowId=_blank is what opens the project in a NEW local window; without it VS Code obeys
// the operator's own window.openFoldersInNewWindow setting.
func (t *CodeTunnel) deepLink() string {
	return "vscode://vscode-remote/tunnel+" + t.TunnelName() + "/" + deepLinkPath(t.cfg) + "?windowId=_blank"
}

// deepLinkPath is the workspace-or-folder path both capability deep links carry (the tunnel's and
// sshd's). It is rooted at the RELATIVE form <work-root-basename>/<project> (e.g. work/proj for the
// production /work/proj working dir), matching the operator-confirmed example — NOT an absolute
// filesystem path. The workspace scan runs against the absolute working dir.
func deepLinkPath(cfg *config.Config) string {
	rel := filepath.Join(filepath.Base(cfg.WorkRoot), cfg.Env.Cwd)
	if ws := singleWorkspaceFile(cfg.LaunchCwd()); ws != "" {
		return filepath.Join(rel, ws)
	}
	return rel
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

// Stop terminates the tunnel process (kill after 5s) and returns to inactive. Idempotent. It takes
// opMu (the same op-lock Start holds) so it serializes against an in-flight Start's spawn sequence
// (WK-04); t.mu is still never held across Wait/Terminate/Kill (getProc/setProc take only the short
// field guard). setProc(nil) BEFORE the reader's EOF flip makes that stale flip a no-op (WK-05).
func (t *CodeTunnel) Stop() {
	t.opMu.Lock()
	defer t.opMu.Unlock()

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

// tunnelArgs builds the `code tunnel` argv. It appends `--install-extension <vsixPath>` IFF present
// (the resolved image-shipped vsix file exists at vsixPath); when present is false it omits the flag
// so `code tunnel` is never handed a missing/empty path. Pure so the install-flag behaviour is
// unit-tested directly — the spawner seam's func(name, env) signature never receives the argv, so
// this is the only place the LOCKED `--install-extension` assertion is testable.
func tunnelArgs(name, vsixPath string, present bool) []string {
	args := []string{"tunnel", "--name", name, "--accept-server-license-terms"}
	if present {
		args = append(args, "--install-extension", vsixPath)
	}
	return args
}

func (t *CodeTunnel) osSpawn(name string, env []string) (tunnelProc, error) {
	// Gate --install-extension on the resolved file's existence (t.vsixPresent), so the flag never
	// points at a path the read-only image does not actually carry.
	cmd := exec.Command("code", tunnelArgs(name, t.vsixPath, t.vsixPresent)...)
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
