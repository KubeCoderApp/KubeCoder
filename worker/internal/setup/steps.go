package setup

import (
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

// Step names, in setup order.
const (
	StepGithubAuth   = "github-auth"
	StepRenderClaude = "render-claude-md"
	StepLaunchClaude = "launch-claude"
	StepRetainServer = "retain-vscode-server"
	StepStartTunnel  = "start-tunnel"
)

// BuildSteps assembles the ordered gating setup steps for rt: github-auth ->
// render-claude-md -> launch-claude -> (tunnel-only) retain-vscode-server ->
// (tunnel-only, enabled iff autoStart) start-tunnel. This is the single place that defines the
// order and which steps are enabled. The launch-claude step restores the whole registry via the
// session manager (empty registry -> one fresh claude). The apt+setup-command sequence is
// advisory and runs in a separate background goroutine (RunAdvisorySetup) — it is not a gating
// step and never affects /readyz.
func BuildSteps(rt *runtime.Runtime, runner wexec.Runner) []setupstate.Step {
	cfg := rt.Config

	steps := []setupstate.Step{
		{Name: StepGithubAuth, Enabled: true, Run: func() error { return WireGithubAuth(cfg, runner) }},
		{Name: StepRenderClaude, Enabled: true, Run: func() error { return RenderAndInstallClaude(cfg) }},
		{Name: StepLaunchClaude, Enabled: true, Run: func() error { return rt.Sessions.RestoreAll() }},
	}

	// retain-vscode-server + start-tunnel: present only when the tunnel capability is enabled.
	// retain-vscode-server runs BEFORE the tunnel and is ALWAYS enabled when the capability is
	// present (independent of autoStart), since an API-triggered start later must still find the
	// server redirect in place; it redirects the version-keyed server tree onto the env's own
	// persistent server dir so it survives pod restarts (D088 / #62). start-tunnel runs during
	// setup only if autoStart, otherwise it is reported skipped (started later via the API). A
	// login_required outcome is not a failure.
	if cfg.TunnelEnabled() {
		steps = append(steps, setupstate.Step{
			Name:    StepRetainServer,
			Enabled: true,
			Run:     func() error { return rt.CodeTunnel.RetainServer() },
		})

		autoStart := cfg.Env.CodeTunnel != nil && cfg.Env.CodeTunnel.AutoStart
		steps = append(steps, setupstate.Step{
			Name:    StepStartTunnel,
			Enabled: autoStart,
			Run: func() error {
				rt.CodeTunnel.Start()
				return nil
			},
		})
	}
	return steps
}
