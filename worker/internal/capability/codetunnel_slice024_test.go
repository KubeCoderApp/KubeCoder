package capability

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// --- Item 1: VS Code server retention (#62, WK-01..WK-04, D088) ---

// newTunnelWithDirs builds a tunnel whose per-pod data dir and shared home live under root, and
// returns (tunnel, dataDir, sharedServerDir). The server-retention target is the dedicated
// persistent dir config.VscodeServerDir() — NOT ~/.vscode-server or ~/.vscode-cli-shared, and in
// production not shared with any other env (a per-env overlay); `shared` here is fixture naming for
// the home root the temp dirs hang off.
func newTunnelWithDirs(t *testing.T) (*CodeTunnel, string, string) {
	t.Helper()
	root := t.TempDir()
	home := filepath.Join(root, "home")
	data := filepath.Join(root, "data")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Tunnel: true, Home: home, VscodeData: data})
	return NewCodeTunnel(cfg), data, cfg.VscodeServerDir()
}

// WK-02: only the version-keyed `servers` location is redirected onto the retention dir; the rest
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
		t.Fatalf("servers should be a symlink onto the retention target: %v", err)
	}
	if dest != serverTarget {
		t.Errorf("servers -> %q, want %q", dest, serverTarget)
	}

	// A file written through the redirect lands on the retention target, not the per-pod overlay
	// path.
	build := filepath.Join(link, "Stable-deadbeef")
	if err := os.MkdirAll(build, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(build, "server.bin"), []byte("payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(serverTarget, "Stable-deadbeef", "server.bin")); err != nil {
		t.Errorf("server payload should resolve onto the retention target: %v", err)
	}

	// The server-retention step moves ONLY the `servers` tree onto the retention target: the tunnel
	// identity, lock, and host-token stay per-pod, and the login is shared separately by reference
	// (the token.json symlink, D110) — none of these data-dir-root files land on the server target.
	for _, f := range []string{"code_tunnel.json", "tunnel-stable.lock", "token.json", "agent-host-token"} {
		if err := os.WriteFile(filepath.Join(data, f), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Lstat(filepath.Join(serverTarget, f)); err == nil {
			t.Errorf("%s must not land on the server-retention target", f)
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
// the lock) is placed on the retention target.
func TestRetainServerLeavesNoPerTunnelStateOnRetentionTarget(t *testing.T) {
	tunnel, _, serverTarget := newTunnelWithDirs(t)

	if err := tunnel.RetainServer(); err != nil {
		t.Fatalf("RetainServer: %v", err)
	}

	// The only thing on the retention target is the (empty) server tree — nothing else.
	for _, f := range []string{"code_tunnel.json", "tunnel-stable.lock", "token.json", "agent-host-token"} {
		if _, err := os.Lstat(filepath.Join(serverTarget, f)); err == nil {
			t.Errorf("retention step placed %s on the retention target", f)
		}
	}
	entries, err := os.ReadDir(serverTarget)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Errorf("retention step pre-populated the retention target with %d entries, want 0", len(entries))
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
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj/DesignAssistant.code-workspace?windowId=_blank"
	if got != want {
		t.Errorf("deepLink = %q, want %q", got, want)
	}
}

// WK-06: zero .code-workspace files → path points at the project folder (relative work/<project>).
func TestDeepLinkNoWorkspaceFile(t *testing.T) {
	tunnel, _ := makeTunnelForCwd(t, "kubecoder-9a4617")
	got := tunnel.deepLink()
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj?windowId=_blank"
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
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj?windowId=_blank"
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

	// handleLine is identity-gated (WK-05): set a current proc so the parsed transition applies.
	p := &fakeProc{alive: true}
	tunnel.setProc(p)

	// The real v1.125.1 banner: the web `Open:` line must NOT flip the tunnel active...
	tunnel.handleLine(p, "  ➜  Open:  https://vscode.dev/tunnel/kubecoder-9a4617")
	if tunnel.Status().State == contracts.TunnelStateActive {
		t.Fatalf("web-URL line must NOT mark the tunnel active (no web-URL scrape)")
	}

	// ...only the `Tunnel:` banner line does.
	tunnel.handleLine(p, "  ➜  Tunnel:   kubecoder-9a4617")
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
	want := "vscode://vscode-remote/tunnel+kubecoder-9a4617/work/proj/DesignAssistant.code-workspace?windowId=_blank"
	if *st.Url != want {
		t.Errorf("url = %q, want %q", *st.Url, want)
	}
}

// --- Item 3: auth-by-reference linking (#65, WK-08..WK-10, D088, by-reference D110) ---
//
// Only the login is shared; the tunnel identity, lock, and host-token stay per-pod. The login is
// REFERENCED via an absolute per-pod symlink onto the shared-home token.json (D110), so the env's
// own code_tunnel.json / tunnel id is never touched and two concurrent envs keep distinct ids.

// WK-08 + WK-09: linking against a shared dir that holds token.json PLUS a stale code_tunnel.json
// references ONLY token.json — the env keeps its own (freshly created) code_tunnel.json / tunnel id;
// the shared code_tunnel.json is never linked or imported.
func TestLinkReferencesAuthNotTunnelID(t *testing.T) {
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
	if err := NewCodeTunnel(cfg).linkSharedAuth(); err != nil {
		t.Fatalf("linkSharedAuth: %v", err)
	}

	// The login is referenced (device login still skipped) — read through the link.
	if got := readFile(t, filepath.Join(data, "token.json")); got != "shared-login" {
		t.Errorf("token.json via link = %q, want the shared login", got)
	}
	// The env's OWN tunnel id is untouched — the shared (stale) one was NOT imported or linked.
	if got := readFile(t, filepath.Join(data, "code_tunnel.json")); got != `{"id":"my-tunnel"}` {
		t.Errorf("code_tunnel.json = %q, want the env's own id (shared one must not be linked)", got)
	}
	// code_tunnel.json is a real per-pod file, not a link onto the shared one.
	if _, err := os.Readlink(filepath.Join(data, "code_tunnel.json")); err == nil {
		t.Errorf("code_tunnel.json must stay a per-pod file, not a link onto the shared dir")
	}
}

// WK-10 (REGRESSION, load-bearing): two independent envs against one shared login do NOT share a
// tunnel id — each keeps its own per-pod code_tunnel.json while BOTH reference the SAME shared
// login via their own absolute per-pod link, and the shared dir never gains a code_tunnel.json.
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

	// Build two envs sharing the SAME home (hence the same shared login) but distinct data dirs,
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

	// Both link their per-pod token.json onto the one shared login.
	if err := envA.linkSharedAuth(); err != nil {
		t.Fatalf("env A linkSharedAuth: %v", err)
	}
	if err := envB.linkSharedAuth(); err != nil {
		t.Fatalf("env B linkSharedAuth: %v", err)
	}
	// handleLine is identity-gated (WK-05): set env A's current proc so reaching active still issues
	// no writeback (the assertion below is that the shared login is untouched).
	pA := &fakeProc{alive: true}
	envA.setProc(pA)
	envA.handleLine(pA, activeBanner("kubecoder-A"))

	// Both reference the SAME shared login (login shared by reference, device login skipped).
	sharedTarget := filepath.Join(shared, "token.json")
	for _, d := range []string{dataA, dataB} {
		dest, err := os.Readlink(filepath.Join(d, "token.json"))
		if err != nil {
			t.Fatalf("%s/token.json should be a symlink: %v", filepath.Base(d), err)
		}
		if dest != sharedTarget {
			t.Errorf("%s/token.json -> %q, want the shared login %q", filepath.Base(d), dest, sharedTarget)
		}
		if got := readFile(t, filepath.Join(d, "token.json")); got != "shared-login" {
			t.Errorf("%s login via link = %q, want shared-login", filepath.Base(d), got)
		}
	}

	// Crucially, their tunnel ids stayed distinct — the link never touches code_tunnel.json.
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

	// The shared dir holds ONLY the login — no env pushed its code_tunnel.json there.
	if _, err := os.Stat(filepath.Join(shared, "code_tunnel.json")); err == nil {
		t.Errorf("a code_tunnel.json leaked into the shared dir")
	}
}
