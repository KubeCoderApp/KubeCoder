package capability

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// activeBanner is the real `code tunnel` v1.125.1 banner line that signals the tunnel is up
// (D088 / Q1). It carries the tunnel name and NO URL.
func activeBanner(name string) string { return "  ➜  Tunnel:   " + name }

func TestParsesDeviceLoginThenActiveAndWritesBack(t *testing.T) {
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

	tunnel.handleLine("To grant access to the server, please log into " +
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

	// simulate the token landing in the per-env data dir after login completes
	if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}

	tunnel.handleLine(activeBanner("ns-proj-abc123"))
	st = tunnel.Status()
	if st.State != contracts.TunnelStateActive {
		t.Fatalf("state = %q, want active", st.State)
	}
	want := "vscode://vscode-remote/tunnel+ns-proj-abc123/work/proj"
	if st.Url == nil || *st.Url != want {
		t.Errorf("url = %v, want %q", st.Url, want)
	}
	if _, err := os.Stat(filepath.Join(shared, "token.json")); err != nil {
		t.Errorf("first login should be written back to shared dir: %v", err)
	}
}

func TestWritebackFiresOnEveryActiveLine(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	data := filepath.Join(root, "data")
	if err := os.MkdirAll(data, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	// First active line with token v1.
	if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("v1"), 0o644); err != nil {
		t.Fatal(err)
	}
	tunnel.handleLine(activeBanner("ns-proj-abc123"))
	if got := readFile(t, filepath.Join(shared, "token.json")); got != "v1" {
		t.Fatalf("first writeback = %q, want v1", got)
	}

	// Token refreshes; a second active line must write back again (no one-shot guard).
	if err := os.WriteFile(filepath.Join(data, "token.json"), []byte("v2"), 0o644); err != nil {
		t.Fatal(err)
	}
	tunnel.handleLine(activeBanner("ns-proj-abc123"))
	if got := readFile(t, filepath.Join(shared, "token.json")); got != "v2" {
		t.Errorf("second writeback = %q, want v2 (writeback on every active line)", got)
	}
}

func TestSeedFromSharedCopiesOnlyAuthToken(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	if err := os.MkdirAll(shared, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("seed"), 0o644); err != nil {
		t.Fatal(err)
	}
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	tunnel := NewCodeTunnel(cfg)

	tunnel.seedFromShared()
	if got := readFile(t, filepath.Join(data, "token.json")); got != "seed" {
		t.Errorf("seeded token = %q, want seed", got)
	}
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
