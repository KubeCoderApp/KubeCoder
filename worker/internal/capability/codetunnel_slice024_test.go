package capability

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// --- Item 1: VS Code server retention (#62, WK-01..WK-04, D088) ---

// newTunnelWithDirs builds a tunnel whose per-pod data dir and shared home live under root, and
// returns (tunnel, dataDir, sharedServerDir). The server-retention target is the dedicated
// shared-home dir config.VscodeServerDir() — NOT ~/.vscode-server or ~/.vscode-cli-shared.
func newTunnelWithDirs(t *testing.T) (*CodeTunnel, string, string) {
	t.Helper()
	root := t.TempDir()
	home := filepath.Join(root, "home")
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	return NewCodeTunnel(cfg), data, cfg.VscodeServerDir()
}

// WK-02: only the version-keyed `servers` location is redirected onto the shared home; the rest
// of the CLI data dir is not. The dedicated target cannot collide with ~/.vscode-server or
// ~/.vscode-cli-shared.
func TestRetainServerRedirectsOnlyServersSubdir(t *testing.T) {
	tunnel, data, serverTarget := newTunnelWithDirs(t)

	if base := filepath.Base(serverTarget); base == ".vscode-server" || base == config.VscodeSharedDirname {
		t.Fatalf("server target %q collides with the Remote server / shared-auth dir", serverTarget)
	}

	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("RetainServer: %v", err)
	}

	link := filepath.Join(data, "servers")
	dest, err := os.Readlink(link)
	if err != nil {
		t.Fatalf("servers should be a symlink onto the shared home: %v", err)
	}
	if dest != serverTarget {
		t.Errorf("servers -> %q, want %q", dest, serverTarget)
	}

	// A file written through the redirect lands on the shared home, not the per-pod overlay path.
	build := filepath.Join(link, "Stable-deadbeef")
	if err := os.MkdirAll(build, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(build, "server.bin"), []byte("payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(serverTarget, "Stable-deadbeef", "server.bin")); err != nil {
		t.Errorf("server payload should resolve onto the shared-home target: %v", err)
	}

	// The rest of the data-dir root (the mutable per-pod tunnel state) is NOT under the shared home.
	for _, f := range []string{"code_tunnel.json", "tunnel-stable.lock", "token.json", "agent-host-token"} {
		if err := os.WriteFile(filepath.Join(data, f), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Lstat(filepath.Join(serverTarget, f)); err == nil {
			t.Errorf("%s must stay per-pod, not on the shared home", f)
		}
	}
}

// WK-03: idempotent + tolerant of an already-present persisted server. Re-running on a restart
// (target already populated, per-pod overlay fresh) leaves the existing server intact.
func TestRetainServerIdempotentKeepsExistingServer(t *testing.T) {
	tunnel, data, serverTarget := newTunnelWithDirs(t)

	// First run, then "download" a server through the redirect.
	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("first RetainServer: %v", err)
	}
	build := filepath.Join(serverTarget, "Stable-deadbeef")
	if err := os.MkdirAll(build, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(build, "server.bin"), []byte("payload"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Simulate a pod restart: the per-pod data dir is fresh (the symlink is gone), the shared
	// target persists.
	if err := os.RemoveAll(data); err != nil {
		t.Fatal(err)
	}

	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("second RetainServer: %v", err)
	}
	// Second run is a success that preserves the existing server contents.
	if got := readFile(t, filepath.Join(data, "servers", "Stable-deadbeef", "server.bin")); got != "payload" {
		t.Errorf("existing server contents = %q, want preserved %q", got, "payload")
	}

	// Running a THIRD time with the symlink already correct is a clean no-op.
	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("third RetainServer (already linked): %v", err)
	}
	if got := readFile(t, filepath.Join(serverTarget, "Stable-deadbeef", "server.bin")); got != "payload" {
		t.Errorf("server contents disturbed by idempotent re-run = %q", got)
	}
}

// WK-04: the retention step touches ONLY the server location — no per-tunnel file (the tunnel id,
// the lock) is placed on the shared home.
func TestRetainServerLeavesNoPerTunnelStateOnSharedHome(t *testing.T) {
	tunnel, _, serverTarget := newTunnelWithDirs(t)

	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("RetainServer: %v", err)
	}

	// The only thing on the shared-home target is the (empty) server tree — nothing else.
	for _, f := range []string{"code_tunnel.json", "tunnel-stable.lock", "token.json", "agent-host-token"} {
		if _, err := os.Lstat(filepath.Join(serverTarget, f)); err == nil {
			t.Errorf("retention step placed %s on the shared home", f)
		}
	}
	entries, err := os.ReadDir(serverTarget)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Errorf("retention step pre-populated the shared-home target with %d entries, want 0", len(entries))
	}
}

// --- Item 2: deep-link path rule (#63, WK-05..WK-07, D088) ---

// makeTunnelForCwd builds a tunnel whose env working dir is workRoot/proj (a real, populated dir
// under root), so the deep-link builder can scan it. Returns the tunnel and the project dir.
func makeTunnelForCwd(t *testing.T, tunnelName string) (*CodeTunnel, string) {
	t.Helper()
	root := t.TempDir()
	work := filepath.Join(root, "work")
	proj := filepath.Join(work, "proj")
	if err := os.MkdirAll(proj, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, WorkRoot: work, TunnelName: tunnelName})
	return NewCodeTunnel(cfg), proj
}

// WK-06: exactly one .code-workspace in the root → path points at that file.
func TestDeepLinkSingleWorkspaceFile(t *testing.T) {
	tunnel, proj := makeTunnelForCwd(t, "kubecoder-9a4617")
	if err := os.WriteFile(filepath.Join(proj, "DesignAssistant.code-workspace"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	got := tunnel.deepLink()
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj/DesignAssistant.code-workspace"
	if got != want {
		t.Errorf("deepLink = %q, want %q", got, want)
	}
}

// WK-06: zero .code-workspace files → path points at the project folder (relative work/<project>).
func TestDeepLinkNoWorkspaceFile(t *testing.T) {
	tunnel, _ := makeTunnelForCwd(t, "kubecoder-9a4617")
	got := tunnel.deepLink()
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj"
	if got != want {
		t.Errorf("deepLink = %q, want %q", got, want)
	}
}

// WK-06: two-or-more .code-workspace files → path points at the project folder (else case).
func TestDeepLinkMultipleWorkspaceFiles(t *testing.T) {
	tunnel, proj := makeTunnelForCwd(t, "kubecoder-9a4617")
	for _, n := range []string{"a.code-workspace", "b.code-workspace"} {
		if err := os.WriteFile(filepath.Join(proj, n), []byte("{}"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	got := tunnel.deepLink()
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj"
	if got != want {
		t.Errorf("deepLink = %q, want %q", got, want)
	}
}

// WK-05 + WK-07: the active status carries the vscode:// deep link and NO https://vscode.dev/ web
// URL, and the active signal keys on the real banner line, never on a web URL in stdout.
func TestActiveStatusCarriesDeepLinkAndNoWebURL(t *testing.T) {
	tunnel, proj := makeTunnelForCwd(t, "kubecoder-9a4617")
	if err := os.WriteFile(filepath.Join(proj, "DesignAssistant.code-workspace"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}

	// The real v1.125.1 banner: the web `Open:` line must NOT flip the tunnel active...
	tunnel.handleLine("  ➜  Open:  https://vscode.dev/tunnel/kubecoder-9a4617")
	if tunnel.Status().State == contracts.TunnelStateActive {
		t.Fatalf("web-URL line must NOT mark the tunnel active (no web-URL scrape)")
	}

	// ...only the `Tunnel:` banner line does.
	tunnel.handleLine("  ➜  Tunnel:   kubecoder-9a4617")
	st := tunnel.Status()
	if st.State != contracts.TunnelStateActive {
		t.Fatalf("state = %q, want active on the banner line", st.State)
	}
	if st.Url == nil {
		t.Fatal("active status has no url")
	}
	if !strings.HasPrefix(*st.Url, "vscode://vscode-remote/tunnel+") {
		t.Errorf("url = %q, want a vscode:// deep link", *st.Url)
	}
	if strings.HasPrefix(*st.Url, "https://vscode.dev/") {
		t.Errorf("url = %q, must not be the web URL", *st.Url)
	}
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj/DesignAssistant.code-workspace"
	if *st.Url != want {
		t.Errorf("url = %q, want %q", *st.Url, want)
	}
}

// --- Item 3: auth-only seed/writeback (#65, WK-08..WK-10, D088) ---

// WK-08 + WK-09: seeding from a shared dir that holds token.json PLUS a stale code_tunnel.json
// imports ONLY token.json — the env keeps its own (freshly created) code_tunnel.json / tunnel id.
func TestSeedImportsAuthNotTunnelID(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	if err := os.MkdirAll(shared, 0o755); err != nil {
		t.Fatal(err)
	}
	// The live-incident shape: the shared dir leaked a tunnel id alongside the login.
	if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("shared-login"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(shared, "code_tunnel.json"), []byte(`{"id":"shared-tunnel"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	data := filepath.Join(root, "data")
	if err := os.MkdirAll(data, 0o755); err != nil {
		t.Fatal(err)
	}
	// This env already minted its own tunnel id.
	if err := os.WriteFile(filepath.Join(data, "code_tunnel.json"), []byte(`{"id":"my-tunnel"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	NewCodeTunnel(cfg).seedFromShared()

	// The login WAS seeded (device login still skipped).
	if got := readFile(t, filepath.Join(data, "token.json")); got != "shared-login" {
		t.Errorf("token.json = %q, want the shared login seeded", got)
	}
	// The env's OWN tunnel id is untouched — the shared (stale) one was NOT imported.
	if got := readFile(t, filepath.Join(data, "code_tunnel.json")); got != `{"id":"my-tunnel"}` {
		t.Errorf("code_tunnel.json = %q, want the env's own id (shared one must not be imported)", got)
	}
}

// WK-10 (REGRESSION, load-bearing): two independent envs against one shared auth dir do NOT share
// a tunnel id — each keeps its own code_tunnel.json after both seed and one writes back, while
// both still skip device login.
func TestTwoEnvsDoNotShareTunnelID(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "home")
	shared := filepath.Join(home, ".vscode-cli-shared")
	if err := os.MkdirAll(shared, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(shared, "token.json"), []byte("shared-login"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Build two envs sharing the SAME home (hence the same shared dir) but distinct data dirs,
	// each having already minted its own tunnel id.
	newEnv := func(dataName, tunnelID string) (*CodeTunnel, string) {
		data := filepath.Join(root, dataName)
		if err := os.MkdirAll(data, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(data, "code_tunnel.json"), []byte(tunnelID), 0o644); err != nil {
			t.Fatal(err)
		}
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
		return NewCodeTunnel(cfg), data
	}

	envA, dataA := newEnv("dataA", `{"id":"tunnel-A"}`)
	envB, dataB := newEnv("dataB", `{"id":"tunnel-B"}`)

	// Both seed from the shared auth; env A reaches active and writes back.
	envA.seedFromShared()
	envB.seedFromShared()
	envA.handleLine(activeBanner("kubecoder-A"))
	_ = envB // env B never writes back in this scenario

	// Both skipped device login (each got the shared login).
	if got := readFile(t, filepath.Join(dataA, "token.json")); got != "shared-login" {
		t.Errorf("env A token = %q, want shared-login (login skipped)", got)
	}
	if got := readFile(t, filepath.Join(dataB, "token.json")); got != "shared-login" {
		t.Errorf("env B token = %q, want shared-login (login skipped)", got)
	}

	// Crucially, their tunnel ids stayed distinct — neither seed nor writeback shared them.
	idA := readFile(t, filepath.Join(dataA, "code_tunnel.json"))
	idB := readFile(t, filepath.Join(dataB, "code_tunnel.json"))
	if idA != `{"id":"tunnel-A"}` {
		t.Errorf("env A tunnel id = %q, want its own tunnel-A", idA)
	}
	if idB != `{"id":"tunnel-B"}` {
		t.Errorf("env B tunnel id = %q, want its own tunnel-B", idB)
	}
	if idA == idB {
		t.Fatalf("REGRESSION #65: two envs ended up sharing tunnel id %q", idA)
	}

	// The writeback did NOT push env A's tunnel id into the shared dir (only token.json round-trips).
	if _, err := os.Stat(filepath.Join(shared, "code_tunnel.json")); err == nil {
		t.Errorf("writeback leaked code_tunnel.json into the shared dir")
	}
}
