package capability

import (
	"bufio"
	"context"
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

// authTokenFile is the account login credential — the ONLY file shared across envs (D110): the
// per-pod data dir's token.json is an absolute symlink into the shared home, so only the login is
// shared; the tunnel identity, lock, and host-token stay per-pod. serversSubdir is the version-keyed
// server tree under the per-pod data-dir root that the retention step redirects onto the shared home
// (D088). The CLI's tunnel-state file (code_tunnel.json) and its tunnel lock stay per-pod and are
// never shared (D088 / #65), so the worker never names them here.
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
	cfg    *config.Config
	mu     sync.Mutex
	status contracts.TunnelStatus
	proc   tunnelProc

	// opMu serializes the two public entry points end-to-end: the whole running-check -> spawn ->
	// generation-bump -> handle-store sequence in startExclusive (Start's exclusive section), and
	// the whole Terminate -> Wait -> Kill sequence in Stop. It is DISTINCT from t.mu, which guards
	// ONLY bare field reads/writes. The two locks nest in exactly one order — opMu outer, t.mu
	// inner (never the reverse; see the lock-ordering note on startExclusive) — so an overlapping
	// Start can never double-spawn or race a Stop mid-teardown.
	opMu sync.Mutex
	// generation counts successful spawns, bumped once per startExclusive success under t.mu. It
	// gates whether a given readOutput goroutine's terminal EOF handling is allowed to mutate
	// t.status — see markInactiveIfCurrent.
	generation uint64

	// vsixPath/vsixPresent are the resolved image-shipped extension vsix (../share/extension.vsix,
	// sibling of the worker executable) and whether that read-only file actually exists. They are
	// resolved by the current Start() so osSpawn never hands `code tunnel` an --install-extension
	// path for a file that does not exist. They are written by Start() right before t.spawn and read
	// by osSpawn synchronously on the SAME goroutine within that same Start() call, so they need no
	// mutex — do NOT add one.
	vsixPath    string
	vsixPresent bool

	// seams (overridable in tests)
	spawn          spawner
	newClock       func() tunnelClock
	unregisterExec func(ctx context.Context, env []string) (string, error)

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
	t.unregisterExec = t.osUnregister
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

// resolveVsix is the vsix resolver seam (tests override it to force the present/absent branch and
// assert the argv then includes/OMITS --install-extension). Production wires vscodeext.VsixPath,
// which locates the image-shipped vsix relative to the worker executable and reports its presence.
var resolveVsix = vscodeext.VsixPath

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

// bumpGeneration increments and returns the new generation under t.mu. Called once per successful
// spawn (from startExclusive) — never from a t.mu-held helper reached any other way.
func (t *CodeTunnel) bumpGeneration() uint64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.generation++
	return t.generation
}

// currentGeneration reads t.generation under t.mu.
func (t *CodeTunnel) currentGeneration() uint64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.generation
}

// Start links the per-pod login onto the shared-home token, spawns the tunnel, and watches for an
// immediate login prompt or URL before answering. The running-check -> spawn -> generation-bump ->
// handle-store -> reader-launch sequence is serialized end-to-end behind opMu (startExclusive), so
// an overlapping second Start can never spawn a duplicate process or orphan the first — whichever
// call arrives second sees the first's live proc and returns without spawning. The settle poll
// (awaitSettle) then runs WITHOUT opMu held, so a concurrent Stop is never blocked for that ~4s
// window.
func (t *CodeTunnel) Start() contracts.TunnelStatus {
	if !t.startExclusive() {
		return t.Status()
	}
	return t.awaitSettle()
}

// startExclusive runs the re-entry guard, linkSharedAuth, vsix resolution, spawn, generation bump,
// handle-store, and reader-goroutine launch as ONE atomic section under opMu — the opMu-guarded
// entry point Start funnels through. It returns true only when THIS call spawned a new process
// (so Start should run the settle poll); false when a live tunnel already existed (no spawn) or
// the spawn failed (nothing to settle-poll for; status is already set to inactive).
//
// Lock ordering (the real invariant): opMu is the OUTER lock here — running()/set()/setProc()/
// bumpGeneration each briefly take the INNER t.mu. This section must never itself acquire opMu
// (it already holds it) and must never hold t.mu across linkSharedAuth/spawn (both t.mu-non-
// reentrant and unbounded-ish I/O) — see the struct-level lock-ordering comment.
func (t *CodeTunnel) startExclusive() bool {
	t.opMu.Lock()
	defer t.opMu.Unlock()

	if t.running() {
		return false
	}

	if err := t.linkSharedAuth(); err != nil {
		slog.Error("link tunnel auth failed; continuing", "error", err)
	}
	// Resolve the image-shipped extension vsix and gate the argv on its presence (read synchronously
	// by osSpawn on this same goroutine within this opMu-held section — no mutex; see the
	// vsixPath/vsixPresent field comment). No runtime write — the vsix rides read-only in the image.
	t.vsixPath, t.vsixPresent = resolveVsix()
	if t.vsixPresent {
		slog.Info("found extension vsix", "path", t.vsixPath)
	} else {
		slog.Warn("no extension vsix found; skipping --install-extension — run scripts/package-extension.sh")
	}
	name := t.TunnelName()
	slog.Info("starting tunnel", "name", name)
	proc, err := t.spawn(name, t.tunnelEnv())
	if err != nil {
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateInactive})
		slog.Error("tunnel spawn failed", "error", err)
		return false
	}
	gen := t.bumpGeneration()
	t.setProc(proc)
	t.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})
	go t.readOutput(proc, gen)
	return true
}

// awaitSettle is the existing ~4s poll loop for an immediate login-prompt/URL, run WITHOUT opMu
// held (a concurrent Stop is never blocked for this window). Unchanged loop body.
func (t *CodeTunnel) awaitSettle() contracts.TunnelStatus {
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

func (t *CodeTunnel) readOutput(proc tunnelProc, gen uint64) {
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
	// process exited: only mutate status if gen is still the CURRENT generation (see
	// markInactiveIfCurrent) — a stale reader belonging to a since-superseded process can never
	// clobber its successor's status.
	t.markInactiveIfCurrent(gen)
	slog.Info("tunnel process exited")
}

// markInactiveIfCurrent flips status to inactive IFF gen is still the current generation AND the
// status is not already inactive — both conditions evaluated and (when true) acted on inside ONE
// t.mu critical section, so there is no TOCTOU window. A stale reader (gen != t.generation — a
// newer process has since spawned) is a no-op, so it can never clobber the successor's status. A
// current-but-already-inactive reader (e.g. Stop already set inactive; Stop does not bump the
// generation, so the reader's gen still matches) is ALSO a no-op — this preserves the pre-existing
// "only fire on a genuine transition" guard, so the reader never pokes a spurious second
// status-changed signal on an already-inactive tunnel. set() itself is not reusable here (t.mu is
// non-reentrant), so the mutation is inlined under the already-held lock.
func (t *CodeTunnel) markInactiveIfCurrent(gen uint64) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.generation != gen || t.status.State == contracts.TunnelStateInactive {
		return
	}
	t.status = contracts.TunnelStatus{State: contracts.TunnelStateInactive}
	t.statusSignal()
}

func (t *CodeTunnel) handleLine(line string) {
	// The `  ➜  Tunnel:   <name>` banner line means the tunnel registered (D088): build the
	// deep link independently from the tunnel name + the workspace rule — NEVER from the web URL.
	if tunnelUpRe.MatchString(line) {
		url := t.deepLink()
		t.set(contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})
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

// Stop terminates the tunnel process (kill after 5s) and returns to inactive. Idempotent. The
// whole Terminate -> Wait -> Kill sequence runs under opMu — the SAME lock startExclusive's
// running-check -> spawn -> handle-store sequence uses — so a Start racing a Stop blocks on opMu
// until the Stop fully completes (including its up-to-5s Wait): a Start can never interleave
// mid-kill and resurrect a handle Stop is in the middle of tearing down.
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

// unregisterTimeout bounds the clean-shutdown `code tunnel unregister` so it can never block
// teardown past the kubelet grace (10s shutdownTimeout + 5s fits the 30s grace; 5s matches Stop's
// process-kill wait).
const unregisterTimeout = 5 * time.Second

// Unregister releases the env's durable dev-tunnel registration slot on clean shutdown by running
// `code tunnel unregister` against the per-pod data dir (D123 / #87). The dev-tunnel registration
// outlives the local `code tunnel` process, so a clean stop/delete that did not unregister would
// orphan the Microsoft per-user slot. It is gated on Enabled() (a no-op when the env carries no
// code-tunnel capability) and is BEST-EFFORT: a non-zero exit or a timeout is logged and swallowed
// so it can never block or fail the rest of teardown (RE-04). Bounded at unregisterTimeout via an
// exec.CommandContext-backed seam — wexec.Runner.Run is blocking with no context and is NOT used
// here (D3.2).
func (t *CodeTunnel) Unregister() {
	if !t.Enabled() {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), unregisterTimeout)
	defer cancel()
	if _, err := t.unregisterExec(ctx, t.tunnelEnv()); err != nil {
		slog.Warn("tunnel unregister failed", "error", err)
		return
	}
	slog.Info("tunnel unregistered")
}

// unregisterArgs builds the `code tunnel unregister` argv tail (everything after the `code` binary).
// It is pure so the LOCKED argv assertion is unit-testable directly — the unregisterExec seam's
// func(ctx, env) signature never receives the argv, so this is the only place that assertion can bite
// (mirrors tunnelArgs). NO --name: the subcommand acts on the data dir's code_tunnel.json.
func unregisterArgs() []string {
	return []string{"tunnel", "unregister"}
}

// osUnregister is the production unregisterExec seam: it runs `code tunnel unregister` (NO --name —
// the subcommand acts on the data dir's code_tunnel.json) bounded by ctx, with the same tunnelEnv()
// (process env + VSCODE_CLI_DATA_DIR + the keychain vars) the tunnel process runs with, returning
// the combined output. exec.CommandContext kills the process when ctx's 5s deadline fires.
func (t *CodeTunnel) osUnregister(ctx context.Context, env []string) (string, error) {
	cmd := exec.CommandContext(ctx, "code", unregisterArgs()...)
	cmd.Env = env
	out, err := cmd.CombinedOutput()
	return string(out), err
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
