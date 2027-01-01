package headless

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/fleetmcp"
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

// A strict MCP config keeps the fleet registration: strict only passes `claude` its flag, which
// ignores what does not arrive as `--mcp-config`, and the registration does. disableFleetAdmin is
// the knob that drops it, and with strict the session carries the create-supplied list alone.
func TestStrictMCPConfigKeepsTheFleetRegistration(t *testing.T) {
	cfg := grantedConfig(t)
	e, sp := newTestEngineWith(t, cfg)
	strict, _ := e.Create(contracts.HeadlessCreateRequest{
		StrictMcpConfig: true,
		McpConfig:       []string{".mcp.json"},
	})
	assertArgv(t, spawnArgvForTurn(t, e, sp, strict.Name), argvWith(
		"--strict-mcp-config",
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", filepath.Join(cfg.ManagedClaudeMdDir, fleetmcp.ConfigFile),
		"--mcp-config", ".mcp.json",
	))

	closed, _ := e.Create(contracts.HeadlessCreateRequest{
		StrictMcpConfig:   true,
		DisableFleetAdmin: true,
		McpConfig:         []string{".mcp.json"},
	})
	assertArgv(t, spawnArgvForTurn(t, e, sp, closed.Name), argvWith(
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

// setFleetCredential puts the pair the controller projects onto a granted environment's dev container
// into the worker's own environment, which every turn's spawn copies.
func setFleetCredential(t *testing.T) {
	t.Helper()
	t.Setenv(fleetmcp.URLEnvVar, "http://adapter")
	t.Setenv(fleetmcp.TokenEnvVar, "bearer")
}

// A session created with disableFleetAdmin spawns every turn without the fleet registration and
// without the adapter's credential, while a sibling session in the same granted environment keeps
// both — the knob is the session's, not the environment's.
func TestDisableFleetAdminDropsTheRegistrationAndTheCredential(t *testing.T) {
	setFleetCredential(t)
	cfg := grantedConfig(t)
	e, sp := newTestEngineWith(t, cfg)

	off, _ := e.Create(contracts.HeadlessCreateRequest{DisableFleetAdmin: true, McpConfig: []string{".mcp.json"}})
	on, _ := e.Create(contracts.HeadlessCreateRequest{McpConfig: []string{".mcp.json"}})

	for turn := 1; turn <= 2; turn++ { // re-read every turn, not cached into turn 1
		assertArgv(t, spawnArgvForTurn(t, e, sp, off.Name), argvWith(
			"--settings", crossSessionRefusalSettings,
			"--mcp-config", ".mcp.json",
		))
		env := sp.lastCall(t).env
		for _, name := range []string{fleetmcp.URLEnvVar, fleetmcp.TokenEnvVar} {
			if n := envCount(env, name); n != 0 {
				t.Errorf("turn %d: %s present %d times in a disableFleetAdmin session, want 0", turn, name, n)
			}
		}
	}

	assertArgv(t, spawnArgvForTurn(t, e, sp, on.Name), argvWith(
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", filepath.Join(cfg.ManagedClaudeMdDir, fleetmcp.ConfigFile),
		"--mcp-config", ".mcp.json",
	))
	env := sp.lastCall(t).env
	assertEnvOnce(t, env, fleetmcp.URLEnvVar, "http://adapter")
	assertEnvOnce(t, env, fleetmcp.TokenEnvVar, "bearer")
}

// On an environment without the grant the knob changes nothing: a session created with it spawns the
// argv and the environment a session created without it does, and neither carries a registration.
func TestDisableFleetAdminOnAnUngrantedEnvironmentChangesNothing(t *testing.T) {
	// An ungranted pod carries neither variable, whatever environment the suite itself runs in.
	for _, name := range []string{fleetmcp.URLEnvVar, fleetmcp.TokenEnvVar} {
		t.Setenv(name, "")
		os.Unsetenv(name)
	}
	e, sp := newTestEngine(t)
	with, _ := e.Create(contracts.HeadlessCreateRequest{DisableFleetAdmin: true})
	without, _ := e.Create(contracts.HeadlessCreateRequest{})

	withArgv := spawnArgvForTurn(t, e, sp, with.Name)
	withEnv := sp.lastCall(t).env
	withoutArgv := spawnArgvForTurn(t, e, sp, without.Name)
	withoutEnv := sp.lastCall(t).env

	assertArgv(t, withArgv, argvWith("--settings", crossSessionRefusalSettings))
	assertArgv(t, withoutArgv, withArgv)
	if !slices.Equal(withEnv, withoutEnv) {
		t.Errorf("spawn env differs with disableFleetAdmin on an ungranted environment:\nwith    %v\nwithout %v", withEnv, withoutEnv)
	}
}
