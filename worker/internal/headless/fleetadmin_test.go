package headless

import (
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/fleetmcp"
)

// grantedConfig is testConfig() for an environment holding the `fleetAdmin` capability, with the
// managed dir the registration is written into pointed at a temp path.
func grantedConfig(t *testing.T) *config.Config {
	t.Helper()
	return &config.Config{
		WorkRoot:           "/work",
		Env:                contracts.WorkerEnvConfig{Cwd: "proj", FleetAdmin: true},
		ManagedClaudeMdDir: t.TempDir(),
	}
}

// A headless turn in a granted environment carries the fleet registration, on every turn and
// alongside whatever configs the create request asked for — the same reach the interactive launch
// line has.
func TestHeadlessTurnCarriesTheFleetRegistration(t *testing.T) {
	cfg := grantedConfig(t)
	fleet := filepath.Join(cfg.ManagedClaudeMdDir, fleetmcp.ConfigFile)
	e, sp := newTestEngineWith(t, cfg)

	snap, _ := e.Create(contracts.HeadlessCreateRequest{McpConfig: []string{".mcp.json"}})
	want := argvWith(
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", fleet,
		"--mcp-config", ".mcp.json",
	)
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), want)
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), want) // per-turn, not folded into turn 1

	// The create request's own list is not mutated by the turn that prepends to it: a caller reading
	// the session back sees what it asked for.
	e.mu.Lock()
	got := e.sessions[snap.Name].mcpConfig
	e.mu.Unlock()
	if len(got) != 1 || got[0] != ".mcp.json" {
		t.Errorf("session mcpConfig = %v, want the create-supplied list alone", got)
	}
}

// A create that asked for no MCP config at all still spawns one `--mcp-config` pair in a granted
// environment — the case docs/api/worker-api.md's headless-create surface states.
func TestHeadlessTurnWithNoRequestedConfigCarriesTheFleetRegistration(t *testing.T) {
	cfg := grantedConfig(t)
	e, sp := newTestEngineWith(t, cfg)

	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), argvWith(
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", filepath.Join(cfg.ManagedClaudeMdDir, fleetmcp.ConfigFile),
	))
}

// A caller that asked for a strict MCP config gets a closed set: the fleet registration is dropped,
// exactly as strict already drops the worker's own loopback server.
func TestStrictMCPConfigDropsTheFleetRegistration(t *testing.T) {
	e, sp := newTestEngineWith(t, grantedConfig(t))
	snap, _ := e.Create(contracts.HeadlessCreateRequest{
		StrictMcpConfig: true,
		McpConfig:       []string{".mcp.json"},
	})
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), argvWith(
		"--strict-mcp-config",
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", ".mcp.json",
	))
}

// An environment without the capability spawns the argv it always did.
func TestHeadlessTurnWithoutTheCapabilityCarriesNoRegistration(t *testing.T) {
	e, sp := newTestEngine(t)
	snap, _ := e.Create(contracts.HeadlessCreateRequest{})
	assertArgv(t, spawnArgvForTurn(t, e, sp, snap.Name), argvWith("--settings", crossSessionRefusalSettings))
}
