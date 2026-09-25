package setup

import (
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/fleetmcp"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// testAdapterURL and testAdapterToken stand in for the pair the controller projects onto a granted
// environment's dev container. Neither is a value the chart renders or another fixture carries: the
// token is what makes the "never on disk" assertion below real, and the URL is what proves the
// registration's url is read from the variable rather than hard-coded to the deployed endpoint.
const (
	testAdapterURL   = "http://fleet-adapter.test:9137/mcp"
	testAdapterToken = "fleet-bearer-9f2c"
)

// managedDirEntries is the file set of the per-pod managed dir, sorted.
func managedDirEntries(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read managed dir: %v", err)
	}
	names := make([]string, 0, len(entries))
	for _, e := range entries {
		names = append(names, e.Name())
	}
	sort.Strings(names)
	return names
}

// A granted environment gets the fleet registration in the per-pod managed dir, beside the preamble
// and the managed settings: one Streamable HTTP server at the endpoint the controller projected,
// whose bearer is a ${VAR} reference — the token's VALUE is nowhere in the file, which is the whole
// point of registering by variable (docs/api/worker-api.md).
func TestFleetRegistrationWrittenForAGrantedEnvironment(t *testing.T) {
	t.Setenv(fleetmcp.URLEnvVar, testAdapterURL)
	t.Setenv(fleetmcp.TokenEnvVar, testAdapterToken)
	home := t.TempDir()
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		Home: home, ManagedClaudeMdDir: managedDir, FleetAdmin: true,
	})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	path := filepath.Join(managedDir, fleetmcp.ConfigFile)
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("fleet registration missing: %v", err)
	}
	if info.Mode().Perm() != 0o644 {
		t.Errorf("registration mode = %v, want 0644", info.Mode().Perm())
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), testAdapterToken) {
		t.Errorf("the adapter's bearer landed on disk:\n%s", raw)
	}

	entry, ok := readJSON(t, path)["mcpServers"].(map[string]any)[fleetmcp.ServerKey].(map[string]any)
	if !ok {
		t.Fatalf("no %q server in the registration:\n%s", fleetmcp.ServerKey, raw)
	}
	if entry["type"] != "http" {
		t.Errorf("type = %v, want http", entry["type"])
	}
	if entry["url"] != testAdapterURL {
		t.Errorf("url = %v, want the projected %q", entry["url"], testAdapterURL)
	}
	headers, ok := entry["headers"].(map[string]any)
	if !ok {
		t.Fatalf("headers missing: %v", entry["headers"])
	}
	want := "Bearer ${" + fleetmcp.TokenEnvVar + "}"
	if headers["Authorization"] != want {
		t.Errorf("Authorization = %v, want %q", headers["Authorization"], want)
	}

	// The registration ADDS a server: the worker's own loopback entry in the shared home is
	// untouched, so a granted session carries both (the exclusivity hazard managed-mcp.json has).
	servers := readJSON(t, filepath.Join(home, ".claude.json"))["mcpServers"].(map[string]any)
	if _, ok := servers[mcpServerKey]; !ok {
		t.Errorf("loopback MCP entry lost from the shared home: %v", servers)
	}

	got := managedDirEntries(t, managedDir)
	wantSet := []string{"CLAUDE.md", fleetmcp.ConfigFile, managedSettingsFile}
	if strings.Join(got, ",") != strings.Join(wantSet, ",") {
		t.Errorf("managed dir = %v, want %v", got, wantSet)
	}
}

// Every fleet call says who is calling: the environment id, written literally from env.json, and the
// calling session's name under the in-pod server's own header and expansion, so an interactive session
// sends its name and a headless turn, whose process never gets the variable, sends it empty.
func TestFleetRegistrationSaysWhoIsCalling(t *testing.T) {
	t.Setenv(fleetmcp.URLEnvVar, testAdapterURL)
	managedDir := t.TempDir()
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		Home: home, ManagedClaudeMdDir: managedDir, FleetAdmin: true,
	})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	entry := readJSON(t, filepath.Join(managedDir, fleetmcp.ConfigFile))["mcpServers"].(map[string]any)[fleetmcp.ServerKey].(map[string]any)
	headers := entry["headers"].(map[string]any)
	if headers["X-Kubecoder-Environment-Id"] != cfg.Env.EnvId {
		t.Errorf("X-Kubecoder-Environment-Id = %v, want %q", headers["X-Kubecoder-Environment-Id"], cfg.Env.EnvId)
	}
	if want := "${KUBECODER_SESSION_NAME:-}"; headers["X-Kubecoder-Session-Name"] != want {
		t.Errorf("X-Kubecoder-Session-Name = %v, want %q", headers["X-Kubecoder-Session-Name"], want)
	}
	if len(headers) != 3 {
		t.Errorf("headers = %v, want Authorization and the two caller headers", headers)
	}

	// The session header is the loopback registration's own, key and value alike (D251).
	loopback := readJSON(t, filepath.Join(home, ".claude.json"))["mcpServers"].(map[string]any)[mcpServerKey].(map[string]any)
	for key, value := range loopback["headers"].(map[string]any) {
		if headers[key] != value {
			t.Errorf("fleet header %s = %v, want the loopback registration's %v", key, headers[key], value)
		}
	}
}

// The registration carries the per-server call timeout (fleetmcp.CallTimeoutMs) in milliseconds, and
// it sits above the adapter's 60-minute wait clamp so the clamp is the rung a caller ever hits.
func TestFleetRegistrationCarriesTheCallTimeout(t *testing.T) {
	t.Setenv(fleetmcp.URLEnvVar, testAdapterURL)
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		Home: t.TempDir(), ManagedClaudeMdDir: managedDir, FleetAdmin: true,
	})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	path := filepath.Join(managedDir, fleetmcp.ConfigFile)
	entry := readJSON(t, path)["mcpServers"].(map[string]any)[fleetmcp.ServerKey].(map[string]any)
	timeout, ok := entry["timeout"].(float64)
	if !ok {
		t.Fatalf("timeout missing from the registration: %v", entry)
	}
	if timeout != float64(fleetmcp.CallTimeoutMs) {
		t.Errorf("timeout = %v, want %d ms", timeout, fleetmcp.CallTimeoutMs)
	}
	// The adapter clamps a wait at 60 minutes (mcp-server waits.WAIT_MS_MAX). A registration at or
	// below that would abort a legal maximum wait in flight instead of letting it answer.
	const adapterWaitClampMs = 60 * 60 * 1000
	if fleetmcp.CallTimeoutMs <= adapterWaitClampMs {
		t.Errorf("CallTimeoutMs = %d ms, want more than the adapter's %d ms wait clamp",
			fleetmcp.CallTimeoutMs, adapterWaitClampMs)
	}
}

// An environment that was not granted the capability gets no registration at all — the managed dir
// carries exactly what it carried before the capability existed.
func TestNoFleetRegistrationWithoutTheCapability(t *testing.T) {
	t.Setenv(fleetmcp.URLEnvVar, testAdapterURL)
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		Home: t.TempDir(), ManagedClaudeMdDir: managedDir,
	})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	got := managedDirEntries(t, managedDir)
	want := []string{"CLAUDE.md", managedSettingsFile}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("managed dir = %v, want %v", got, want)
	}
}

// The launch line of a granted environment carries the registration in all three forms a session is
// launched in — fresh, resumed after a pod restart (with its nudge), and fresh with a first
// instruction. `--mcp-config` leads and only flags follow it: the flag is variadic, so a non-flag
// argv entry behind it would be read as a second config file, and the positional prompt is exactly
// that.
func TestLaunchLineCarriesTheFleetRegistration(t *testing.T) {
	const path = "/etc/claude-code/fleet-mcp.json"
	for _, tc := range []struct {
		name string
		want string
	}{
		{"fresh", "claude --mcp-config " + path + " --dangerously-skip-permissions"},
		{"fresh with a first instruction", "claude --mcp-config " + path + " --dangerously-skip-permissions 'do the thing'"},
		{"resume with the nudge", "claude --mcp-config " + path + " --resume 8c1f-abc --dangerously-skip-permissions " + shellQuote(restoreNudge)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sessionID, prompt, nudge := "", "", session.NudgeNone
			switch tc.name {
			case "fresh with a first instruction":
				prompt = "do the thing"
			case "resume with the nudge":
				sessionID, nudge = "8c1f-abc", session.NudgeInterrupted
			}
			inner := innerCommand(BuildClaudeCommand("claude", sessionID, "/work/proj", nudge, prompt, path))
			if !strings.HasSuffix(inner, "exec "+tc.want) {
				t.Errorf("inner command\n  %q\nwants suffix\n  %q", inner, "exec "+tc.want)
			}
		})
	}
}

// Without the capability the launch line is byte-for-byte what it was: no flag, no empty value.
func TestLaunchLineWithoutTheCapabilityCarriesNoMCPConfig(t *testing.T) {
	inner := innerCommand(BuildClaudeCommand("claude", "", "/work/proj", session.NudgeNone, "", ""))
	if strings.Contains(inner, "--mcp-config") {
		t.Errorf("ungranted launch line carries --mcp-config: %q", inner)
	}
	if !strings.HasSuffix(inner, "exec claude --dangerously-skip-permissions") {
		t.Errorf("ungranted launch line changed shape: %q", inner)
	}
}

// The seam between the granted flag and the tmux spawn: the Launcher reads the registration path off
// its own config, so a launch in a granted environment carries it without the caller passing
// anything. This is what makes the argv above the one a real launch builds.
func TestLaunchTmuxCarriesTheRegistrationFromTheConfig(t *testing.T) {
	managedDir := t.TempDir()
	for _, granted := range []bool{true, false} {
		cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
			Home: t.TempDir(), ManagedClaudeMdDir: managedDir, FleetAdmin: granted,
		})
		run := &captureRunner{}
		l := launcherWith(cfg, run, []bool{true})
		if err := l.LaunchSession("claude", "", cfg.LaunchCwd(), session.NudgeNone); err != nil {
			t.Fatalf("LaunchSession: %v", err)
		}
		if len(run.calls) != 1 {
			t.Fatalf("calls = %d, want 1", len(run.calls))
		}
		inner := innerCommand(run.calls[0].Args)
		flag := "--mcp-config " + filepath.Join(managedDir, fleetmcp.ConfigFile)
		if got := strings.Contains(inner, flag); got != granted {
			t.Errorf("granted=%v: inner command %q carries %q = %v", granted, inner, flag, got)
		}
	}
}
