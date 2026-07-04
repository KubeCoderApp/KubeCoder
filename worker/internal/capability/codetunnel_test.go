package capability

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// activeBanner is the real `code tunnel` v1.125.1 banner line that signals the tunnel is up
// (D088 / Q1). It carries the tunnel name and NO URL.
func activeBanner(name string) string { return "  ➜  Tunnel:   " + name }

// TS-02 (D110): the device-login → active parse is unchanged, but auth is now shared BY REFERENCE —
// there is no copy-back. The login that landed in the per-pod data dir (here through the dangling
// link the worker created) is visible in the shared home because the link points there; reaching
// active issues NO writeback.
func TestParsesDeviceLoginThenActive(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	// The env working dir is WorkRoot/cwd (= work/proj relative); make it real so the deep-link
	// builder can scan it for *.code-workspace files.
	work := filepath.Join(root, "work")
	if err := os.MkdirAll(filepath.Join(work, "proj"), 0o755); err != nil {
		t.Fatal(err)
	}
	data := filepath.Join(root, "data")
	if err := os.MkdirAll(data, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, WorkRoot: work, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	// handleLine is now identity-gated (WK-05): set a current proc and pass it, so the parsed
	// transitions apply (setIfCurrent sees this proc as current).
	p := &fakeProc{alive: true}
	tunnel.setProc(p)

	// The worker links the per-pod token.json onto the shared login before spawning.
	if err := tunnel.linkSharedAuth(); err != nil {
		t.Fatalf("linkSharedAuth: %v", err)
	}

	tunnel.handleLine(p, "To grant access to the server, please log into "+
		"https://github.com/login/device and use code ABCD-1234")
	st := tunnel.Status()
	if st.State != contracts.TunnelStateLoginRequired {
		t.Fatalf("state = %q, want login_required", st.State)
	}
	if st.VerificationUri == nil || *st.VerificationUri != "https://github.com/login/device" {
		t.Errorf("verificationUri = %v", st.VerificationUri)
	}
	if st.UserCode == nil || *st.UserCode != "ABCD-1234" {
		t.Errorf("userCode = %v", st.UserCode)
	}

	// The CLI's in-place device-login write lands at the per-pod path, which is the dangling link
	// → it propagates into the shared home (WK-05).
	if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}

	tunnel.handleLine(p, activeBanner("ns-proj-abc123"))
	st = tunnel.Status()
	if st.State != contracts.TunnelStateActive {
		t.Fatalf("state = %q, want active", st.State)
	}
	want := "vscode://vscode-remote/tunnel+ns-proj-abc123/work/proj"
	if st.Url == nil || *st.Url != want {
		t.Errorf("url = %v, want %q", st.Url, want)
	}
	// The login is the shared file — by reference, not copy-back.
	if got := readFile(t, filepath.Join(shared, "token.json")); got != "{}" {
		t.Errorf("shared login via the link = %q, want the device-login bytes (no copy-back)", got)
	}
}

// TS-02-01 (WK-03): linkSharedAuth creates an ABSOLUTE <data>/token.json -> <shared>/token.json
// symlink even when the shared login does not exist yet (a dangling link, the first-ever case).
func TestLinkSharedAuthCreatesAbsoluteDanglingLink(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	if err := tunnel.linkSharedAuth(); err != nil {
		t.Fatalf("linkSharedAuth: %v", err)
	}

	link := filepath.Join(data, "token.json")
	target := filepath.Join(cfg.VscodeSharedDir(), "token.json")
	dest, err := os.Readlink(link)
	if err != nil {
		t.Fatalf("token.json should be a symlink: %v", err)
	}
	if dest != target {
		t.Errorf("token.json -> %q, want the absolute shared target %q", dest, target)
	}
	if !filepath.IsAbs(dest) {
		t.Errorf("link target %q is not absolute", dest)
	}
	// It is dangling: the shared login does not exist yet.
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Errorf("shared login should not exist yet (dangling link): %v", err)
	}
}

// TS-02-02 (WK-05): a write through the dangling link lands in the shared home — the first-ever
// device login propagates with no copy-back step.
func TestLinkSharedAuthWriteThroughDanglingLinkLandsShared(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	if err := tunnel.linkSharedAuth(); err != nil {
		t.Fatalf("linkSharedAuth: %v", err)
	}

	// The CLI writes the login in place at the per-pod path (the dangling link).
	if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("first-login"), 0o644); err != nil {
		t.Fatalf("write through link: %v", err)
	}
	if got := readFile(t, filepath.Join(cfg.VscodeSharedDir(), "token.json")); got != "first-login" {
		t.Errorf("shared login = %q, want the bytes written through the dangling link", got)
	}
}

// TS-02-03 (WK-03): a refresh in the shared home is visible via the link from the env's data dir —
// every env sees the refresh and no stale copy is resurrected.
func TestLinkSharedAuthRefreshVisibleViaLink(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	if err := os.MkdirAll(shared, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("v1"), 0o644); err != nil {
		t.Fatal(err)
	}
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	if err := tunnel.linkSharedAuth(); err != nil {
		t.Fatalf("linkSharedAuth: %v", err)
	}
	if got := readFile(t, filepath.Join(data, "token.json")); got != "v1" {
		t.Fatalf("login via link = %q, want v1", got)
	}

	// Another env refreshes the shared login.
	if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("v2"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := readFile(t, filepath.Join(data, "token.json")); got != "v2" {
		t.Errorf("login via link after refresh = %q, want v2 (refresh visible, no stale copy)", got)
	}
}

// TS-02-04 (WK-03/WK-06): the occupant-removal mirrors RetainServer — a pre-existing regular-file
// token.json and a stale link are each removed and replaced with the correct absolute link, and a
// pre-existing CORRECT link is an idempotent no-op.
func TestLinkSharedAuthOccupantRemoval(t *testing.T) {
	t.Run("regular file occupant is replaced", func(t *testing.T) {
		root := t.TempDir()
		home := filepath.Join(root, "home")
		data := filepath.Join(root, "data")
		if err := os.MkdirAll(data, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("stale-copy"), 0o644); err != nil {
			t.Fatal(err)
		}
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
		tunnel := NewCodeTunnel(cfg)
		if err := tunnel.linkSharedAuth(); err != nil {
			t.Fatalf("linkSharedAuth: %v", err)
		}
		target := filepath.Join(cfg.VscodeSharedDir(), "token.json")
		dest, err := os.Readlink(filepath.Join(data, "token.json"))
		if err != nil {
			t.Fatalf("token.json should now be a symlink: %v", err)
		}
		if dest != target {
			t.Errorf("token.json -> %q, want %q", dest, target)
		}
	})

	t.Run("stale link occupant is replaced", func(t *testing.T) {
		root := t.TempDir()
		home := filepath.Join(root, "home")
		data := filepath.Join(root, "data")
		if err := os.MkdirAll(data, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(filepath.Join(root, "elsewhere", "token.json"), filepath.Join(data, "token.json")); err != nil {
			t.Fatal(err)
		}
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
		tunnel := NewCodeTunnel(cfg)
		if err := tunnel.linkSharedAuth(); err != nil {
			t.Fatalf("linkSharedAuth: %v", err)
		}
		target := filepath.Join(cfg.VscodeSharedDir(), "token.json")
		dest, err := os.Readlink(filepath.Join(data, "token.json"))
		if err != nil {
			t.Fatalf("token.json should be a symlink: %v", err)
		}
		if dest != target {
			t.Errorf("stale link -> %q, want it retargeted to %q", dest, target)
		}
	})

	t.Run("correct link is a no-op", func(t *testing.T) {
		root := t.TempDir()
		home := filepath.Join(root, "home")
		shared := filepath.Join(home, ".vscode-cli-shared")
		if err := os.MkdirAll(shared, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("shared-login"), 0o644); err != nil {
			t.Fatal(err)
		}
		data := filepath.Join(root, "data")
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
		tunnel := NewCodeTunnel(cfg)
		if err := tunnel.linkSharedAuth(); err != nil {
			t.Fatalf("first linkSharedAuth: %v", err)
		}
		// A second run with the correct link already present is a clean no-op that never disturbs
		// the shared login.
		if err := tunnel.linkSharedAuth(); err != nil {
			t.Fatalf("second linkSharedAuth (already linked): %v", err)
		}
		target := filepath.Join(cfg.VscodeSharedDir(), "token.json")
		dest, err := os.Readlink(filepath.Join(data, "token.json"))
		if err != nil || dest != target {
			t.Fatalf("idempotent re-run changed the link: dest=%q err=%v", dest, err)
		}
		if got := readFile(t, filepath.Join(shared, "token.json")); got != "shared-login" {
			t.Errorf("shared login disturbed by idempotent re-run = %q", got)
		}
	})
}

// TS-03 (WK-07): recordingUnregister captures the env an Unregister() drives through the seam. The
// seam's func(ctx, env) signature never receives the argv (it intercepts before osUnregister builds
// it), so the argv is asserted separately against the pure unregisterArgs() builder below.
type recordingUnregister struct {
	calls int
	env   []string
	err   error
}

func (r *recordingUnregister) exec(_ context.Context, env []string) (string, error) {
	r.calls++
	r.env = env
	return "", r.err
}

// TS-03-01 (WK-07): the REAL argv builder osUnregister runs is exactly `tunnel unregister` (no
// --name) — asserted against the production unregisterArgs(), the only place the argv can bite since
// the seam never carries it (mirrors how tunnelArgs is the only testable argv site).
func TestUnregisterArgsAreTunnelUnregisterNoName(t *testing.T) {
	argv := unregisterArgs()
	if len(argv) != 2 || argv[0] != "tunnel" || argv[1] != "unregister" {
		t.Fatalf("unregisterArgs() = %v, want [tunnel unregister]", argv)
	}
	for _, a := range argv {
		if a == "--name" {
			t.Fatalf("unregister argv must NOT carry --name: %v", argv)
		}
	}
}

func TestUnregisterRunsCodeTunnelUnregisterWithTunnelEnv(t *testing.T) {
	data := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)
	rec := &recordingUnregister{}
	tunnel.unregisterExec = rec.exec

	tunnel.Unregister()

	if rec.calls != 1 {
		t.Fatalf("unregisterExec called %d times, want 1", rec.calls)
	}
	// env is tunnelEnv(): membership of the data-dir + the two keychain vars (it also carries the
	// full process env, so assert membership, not an exact set — plan-review Minor-2).
	want := []string{
		"VSCODE_CLI_DATA_DIR=" + data,
		"VSCODE_CLI_USE_FILE_KEYCHAIN=1",
		"VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT=1",
	}
	for _, w := range want {
		if !contains(rec.env, w) {
			t.Errorf("unregister env missing %q; env=%v", w, rec.env)
		}
	}
}

// TS-03-02 (RE-04): a disabled tunnel never invokes the seam — Unregister is gated on Enabled().
func TestUnregisterNoopWhenDisabled(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: false})
	tunnel := NewCodeTunnel(cfg)
	rec := &recordingUnregister{}
	tunnel.unregisterExec = rec.exec

	tunnel.Unregister()

	if rec.calls != 0 {
		t.Errorf("unregisterExec called %d times on a disabled tunnel, want 0", rec.calls)
	}
}

// TS-03-03 (RE-04): an error from the seam (or a ctx timeout) is logged and swallowed — Unregister
// returns without panic and surfaces no error to the caller.
func TestUnregisterSwallowsSeamError(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	rec := &recordingUnregister{err: errors.New("unregister boom")}
	tunnel.unregisterExec = rec.exec

	tunnel.Unregister() // must not panic / must return

	if rec.calls != 1 {
		t.Errorf("unregisterExec called %d times, want 1", rec.calls)
	}
}

func contains(env []string, want string) bool {
	for _, e := range env {
		if e == want {
			return true
		}
	}
	return false
}

func TestTunnelNameVerbatim(t *testing.T) {
	short := NewCodeTunnel(internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, TunnelName: "ns-proj-abc123"}))
	if got := short.TunnelName(); got != "ns-proj-abc123" {
		t.Errorf("short name = %q, want verbatim", got)
	}
	// A >20-char name must pass through unchanged (card #28 — no truncation, no hyphen-strip).
	long := NewCodeTunnel(internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, TunnelName: "pvginkel-designassistant-test"}))
	if got := long.TunnelName(); got != "pvginkel-designassistant-test" {
		t.Errorf("long name = %q, want verbatim 'pvginkel-designassistant-test'", got)
	}
}

// fakeProc is a tunnelProc that reports a fixed alive state and never spawns anything.
// An optional stdout models the spawned process's output stream; when unset, Stdout()
// returns an instantly-EOF reader (the no-reader tests never start a reader goroutine).
type fakeProc struct {
	alive  bool
	stdout io.Reader
}

func (p *fakeProc) Stdout() io.Reader {
	if p.stdout != nil {
		return p.stdout
	}
	return strings.NewReader("")
}
func (p *fakeProc) Running() bool             { return p.alive }
func (p *fakeProc) Terminate() error          { return nil }
func (p *fakeProc) Kill() error               { return nil }
func (p *fakeProc) Wait(_ time.Duration) bool { return true }

// blockingStdout returns a reader that blocks (no data, no EOF) for the life of the test,
// modelling the real long-lived `code tunnel` whose stdout stays open during the settle
// window. The write end is closed at test end so the reader goroutine exits without leaking.
func blockingStdout(t *testing.T) io.Reader {
	t.Helper()
	pr, pw := io.Pipe()
	t.Cleanup(func() { _ = pw.Close() })
	return pr
}

// fakeTunnelClock advances monotonic on sleep instead of waiting. An optional onSleep hook
// fires on each sleep so tests can surface state mid-window deterministically.
type fakeTunnelClock struct {
	now     float64
	onSleep func()
}

func (c *fakeTunnelClock) monotonic() float64 { return c.now }
func (c *fakeTunnelClock) sleep(seconds float64) {
	c.now += seconds
	if c.onSleep != nil {
		c.onSleep()
	}
}

func TestStartReentryGuard(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	// Pre-set a running process and a current status; start() must return it without spawning.
	tunnel.setProc(&fakeProc{alive: true})
	url := "vscode://vscode-remote/tunnel+kubecoder-existing/work/proj"
	tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})

	spawned := false
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		spawned = true
		return &fakeProc{alive: true}, nil
	}

	st := tunnel.Start()
	if spawned {
		t.Errorf("start() spawned a second process despite a running one")
	}
	if st.State != contracts.TunnelStateActive {
		t.Errorf("state = %q, want active (current status returned)", st.State)
	}
}

func TestStartSettleLoopBreaksEarlyOnSurfacedState(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	// The reader goroutine would surface an active state during the settle window; model that
	// by flipping state to active on the first poll sleep, so the loop should break early.
	tunnel.newClock = func() tunnelClock {
		return &fakeTunnelClock{onSleep: func() {
			url := "vscode://vscode-remote/tunnel+kubecoder-ns-proj-abc123/work/proj"
			tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})
		}}
	}
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		return &fakeProc{alive: true, stdout: blockingStdout(t)}, nil
	}

	st := tunnel.Start()
	if st.State != contracts.TunnelStateActive {
		t.Errorf("state = %q, want active (early break)", st.State)
	}
}

func TestStartSettleLoopReturnsStartingAfterWindow(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	tunnel.newClock = func() tunnelClock { return &fakeTunnelClock{} }
	// The reader surfaces nothing; the loop runs the full window then returns starting.
	secondSpawn := 0
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		secondSpawn++
		return &fakeProc{alive: true, stdout: blockingStdout(t)}, nil
	}

	st := tunnel.Start()
	if st.State != contracts.TunnelStateStarting {
		t.Errorf("state = %q, want starting (no surfaced state)", st.State)
	}
	if secondSpawn != 1 {
		t.Errorf("spawn called %d times, want exactly 1", secondSpawn)
	}
}

// recordingProc is a tunnelProc that records Terminate/Kill so a Stop test can prove it terminated
// the EXACT spawned process. It is safe for concurrent use (running() reads it while a Start races).
type recordingProc struct {
	mu         sync.Mutex
	alive      bool
	stdout     io.Reader
	terminates int
	kills      int
}

func (p *recordingProc) Stdout() io.Reader {
	if p.stdout != nil {
		return p.stdout
	}
	return strings.NewReader("")
}
func (p *recordingProc) Running() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.alive
}
func (p *recordingProc) Terminate() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.terminates++
	p.alive = false
	return nil
}
func (p *recordingProc) Kill() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.kills++
	p.alive = false
	return nil
}
func (p *recordingProc) Wait(_ time.Duration) bool { return true }
func (p *recordingProc) terminateCount() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.terminates
}

// TS-04-01 (WK-04): two overlapping Start()s spawn `code tunnel` EXACTLY once (the op-lock serializes
// the running-check -> spawn -> setProc sequence), getProc holds that single proc, and a following
// Stop() Terminates that exact proc (no orphan). Run under -race.
func TestTwoConcurrentStartsSpawnOnceAndStopTerminates(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	tunnel.newClock = func() tunnelClock { return &fakeTunnelClock{} }

	var spawnCount int32
	var pmu sync.Mutex
	var spawned *recordingProc
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		atomic.AddInt32(&spawnCount, 1)
		p := &recordingProc{alive: true, stdout: blockingStdout(t)}
		pmu.Lock()
		spawned = p
		pmu.Unlock()
		return p, nil
	}

	var wg sync.WaitGroup
	wg.Add(2)
	for i := 0; i < 2; i++ {
		go func() { defer wg.Done(); tunnel.Start() }()
	}
	wg.Wait()

	if got := atomic.LoadInt32(&spawnCount); got != 1 {
		t.Fatalf("spawn called %d times, want exactly 1 (overlapping Starts must not double-spawn)", got)
	}
	pmu.Lock()
	want := spawned
	pmu.Unlock()
	if got := tunnel.getProc(); got != want {
		t.Fatalf("getProc() = %p, want the single spawned proc %p (no orphan)", got, want)
	}

	tunnel.Stop()
	if got := tunnel.getProc(); got != nil {
		t.Errorf("getProc() after Stop = %p, want nil", got)
	}
	if got := want.terminateCount(); got != 1 {
		t.Errorf("Terminate called %d times on the spawned proc, want 1 (Stop terminates the live proc)", got)
	}
}

// TS-04-02 (WK-05): a stale reader hitting EOF after a newer proc is current does NOT flip the
// tunnel to inactive — the EOF flip is identity-gated (t.proc == proc), so the current proc's status
// is preserved.
func TestStaleReaderEOFDoesNotClobber(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	proc1 := &fakeProc{} // stale; its stdout is instant EOF
	proc2 := &fakeProc{alive: true}
	tunnel.setProc(proc2)
	url := "vscode://vscode-remote/tunnel+ns-proj-abc123/work/proj"
	tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateActive, Url: &url})

	tunnel.readOutput(proc1) // runs to EOF; its inactive flip must be a no-op (proc2 is current)

	if st := tunnel.Status(); st.State != contracts.TunnelStateActive {
		t.Errorf("state = %q, want active (a stale reader's EOF must not clobber the current proc)", st.State)
	}
}

// TS-04-03 (WK-05): handleLine's active/login sets are identity-gated too — a stale proc's banner
// does not change the status, while the current proc's banner flips it to active.
func TestStaleHandleLineDoesNotClobber(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	proc1 := &fakeProc{} // stale
	proc2 := &fakeProc{alive: true}
	tunnel.setProc(proc2)
	tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})

	tunnel.handleLine(proc1, activeBanner("ns-proj-abc123"))
	if st := tunnel.Status(); st.State != contracts.TunnelStateStarting {
		t.Errorf("state = %q, want starting (a stale handleLine must not change status)", st.State)
	}

	tunnel.handleLine(proc2, activeBanner("ns-proj-abc123"))
	if st := tunnel.Status(); st.State != contracts.TunnelStateActive {
		t.Errorf("state = %q, want active (the current proc's banner flips to active)", st.State)
	}
}

// TS-04-04 (WK-05): the CURRENT proc's EOF still flips the tunnel to inactive — the normal exit path
// (identity matches) marks the tunnel down.
func TestCurrentReaderEOFFlipsInactive(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true})
	tunnel := NewCodeTunnel(cfg)
	proc := &fakeProc{} // stdout is instant EOF
	tunnel.setProc(proc)
	tunnel.set(contracts.TunnelStatus{State: contracts.TunnelStateStarting})

	tunnel.readOutput(proc) // EOF; identity matches -> flips to inactive

	if st := tunnel.Status(); st.State != contracts.TunnelStateInactive {
		t.Errorf("state = %q, want inactive (the current proc's EOF marks the tunnel down)", st.State)
	}
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// --- TS-02: code tunnel argv — the pure tunnelArgs builder + Start() gate (--install-extension) ---

// argvContainsFlag reports whether argv contains `--install-extension <value>` as adjacent
// elements.
func argvContainsFlag(argv []string, value string) bool {
	for i := 0; i+1 < len(argv); i++ {
		if argv[i] == "--install-extension" && argv[i+1] == value {
			return true
		}
	}
	return false
}

// TS-02-01: with present=true (a real vsix at vsixPath) the argv includes
// `--install-extension <vsixPath>` right after `--accept-server-license-terms`, AND the vsix
// bytes are present at that path. This is the LOCKED real-path assertion, driven via the pure
// builder (the fake spawner's func(name, env) signature never receives the argv).
func TestTunnelArgsInstallsExtensionWhenPresent(t *testing.T) {
	// Write a non-empty vsix to a test-owned path and pass that exact path into the builder,
	// modelling what osSpawn does with the resolved vsixPath after Start() found it.
	vsixPath := filepath.Join(t.TempDir(), "extension.vsix")
	want := []byte("PK\x03\x04 fake vsix payload")
	if err := os.WriteFile(vsixPath, want, 0o644); err != nil {
		t.Fatal(err)
	}

	argv := tunnelArgs("ns-proj-abc123", vsixPath, true)

	wantPrefix := []string{"tunnel", "--name", "ns-proj-abc123", "--accept-server-license-terms"}
	for i, w := range wantPrefix {
		if i >= len(argv) || argv[i] != w {
			t.Fatalf("argv = %v, want prefix %v", argv, wantPrefix)
		}
	}
	if !argvContainsFlag(argv, vsixPath) {
		t.Fatalf("argv = %v, want --install-extension %s", argv, vsixPath)
	}
	// The flag follows the license-terms flag (the install rides the existing argv tail).
	if argv[len(wantPrefix)] != "--install-extension" || argv[len(wantPrefix)+1] != vsixPath {
		t.Fatalf("argv = %v, want --install-extension %s after %q", argv, vsixPath, wantPrefix[len(wantPrefix)-1])
	}
	// The vsix bytes are present at the path the argv references.
	if got := readFile(t, vsixPath); got != string(want) {
		t.Fatalf("vsix bytes at %s = %q, want %q", vsixPath, got, want)
	}
}

// TS-02-02: with present=false (no real vsix at the resolved path) the REQUIRED behavioural
// assertion is that the argv OMITS `--install-extension` and the rest of the argv is unchanged.
func TestTunnelArgsOmitsExtensionWhenAbsent(t *testing.T) {
	argv := tunnelArgs("ns-proj-abc123", "/opt/kubecoder/share/extension.vsix", false)

	want := []string{"tunnel", "--name", "ns-proj-abc123", "--accept-server-license-terms"}
	if len(argv) != len(want) {
		t.Fatalf("argv = %v, want exactly %v (no --install-extension)", argv, want)
	}
	for i := range want {
		if argv[i] != want[i] {
			t.Fatalf("argv = %v, want %v", argv, want)
		}
	}
	for _, a := range argv {
		if a == "--install-extension" {
			t.Fatalf("argv = %v must omit --install-extension when no vsix is embedded", argv)
		}
	}
}

// TS-02-03: an ABSENT resolved vsix must gate the argv to the absent branch — Start() stores the
// resolver result in t.vsixPath/t.vsixPresent, so a present=false from the resolver seam leaves
// vsixPresent=false and the argv osSpawn would build OMITS --install-extension (the file does not
// exist; the flag must not point at a missing path). Replaces TestStartWriteFailureOmitsInstallExtension.
func TestStartResolverAbsentOmitsInstallExtension(t *testing.T) {
	prev := resolveVsix
	t.Cleanup(func() { resolveVsix = prev })
	const path = "/opt/kubecoder/share/extension.vsix"
	resolveVsix = func() (string, bool) { return path, false }

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, TunnelName: "ns-proj-abc123"})
	tunnel := NewCodeTunnel(cfg)
	tunnel.newClock = func() tunnelClock { return &fakeTunnelClock{} }
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		return &fakeProc{alive: true, stdout: blockingStdout(t)}, nil
	}

	tunnel.Start()

	if tunnel.vsixPresent {
		t.Fatalf("vsixPresent = true after the resolver reported absent, want false")
	}
	argv := tunnelArgs("ns-proj-abc123", tunnel.vsixPath, tunnel.vsixPresent)
	for _, a := range argv {
		if a == "--install-extension" {
			t.Fatalf("argv = %v must omit --install-extension when the resolved vsix is absent", argv)
		}
	}
}

// TS-02-04: a PRESENT resolved vsix gates the argv to the present branch: Start() stores
// vsixPath/vsixPresent and the argv osSpawn builds includes --install-extension <t.vsixPath>.
// Replaces TestStartWriteSuccessIncludesInstallExtension.
func TestStartResolverPresentIncludesInstallExtension(t *testing.T) {
	prev := resolveVsix
	t.Cleanup(func() { resolveVsix = prev })
	const path = "/opt/kubecoder/share/extension.vsix"
	resolveVsix = func() (string, bool) { return path, true }

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, TunnelName: "ns-proj-abc123"})
	tunnel := NewCodeTunnel(cfg)
	tunnel.newClock = func() tunnelClock { return &fakeTunnelClock{} }
	tunnel.spawn = func(string, []string) (tunnelProc, error) {
		return &fakeProc{alive: true, stdout: blockingStdout(t)}, nil
	}

	tunnel.Start()

	if !tunnel.vsixPresent {
		t.Fatalf("vsixPresent = false after the resolver reported present, want true")
	}
	if tunnel.vsixPath != path {
		t.Fatalf("vsixPath = %q, want %q (the resolver's path)", tunnel.vsixPath, path)
	}
	argv := tunnelArgs("ns-proj-abc123", tunnel.vsixPath, tunnel.vsixPresent)
	if !argvContainsFlag(argv, path) {
		t.Fatalf("argv = %v, want --install-extension %s when the vsix is present", argv, path)
	}
}
