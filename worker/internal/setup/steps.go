package setup

import (
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

// Step names, in setup order.
const (
	StepGithubAuth   = "github-auth"
	StepSetupHooks   = "setup-hooks"
	StepRenderClaude = "render-claude-md"
	StepVSCodeTasks  = "write-vscode-tasks"
	StepLaunchClaude = "launch-claude"
	StepStartTunnel  = "start-tunnel"
)

// BuildSteps assembles the ordered setup steps for rt: github-auth -> setup-hooks ->
// render-claude-md -> write-vscode-tasks -> launch-claude -> (optional, enabled iff autoStart)
// start-tunnel. This is the single place that defines the order and which steps are enabled.
// write-vscode-tasks is a SEPARATE step (not folded into render-claude-md) so a tasks-write
// failure is attributed cleanly on /readyz. The launch-claude step restores the whole registry
// via the session manager (empty registry -> one fresh claude).
func BuildSteps(rt *runtime.Runtime, runner wexec.Runner) []setupstate.Step {
	cfg := rt.Config

	steps := []setupstate.Step{
		{Name: StepGithubAuth, Enabled: true, Run: func() error { return WireGithubAuth(cfg, runner) }},
		{Name: StepSetupHooks, Enabled: true, Run: func() error { return RunSetupHooks(cfg, runner) }},
		{Name: StepRenderClaude, Enabled: true, Run: func() error { return RenderAndInstallClaude(cfg) }},
		{Name: StepVSCodeTasks, Enabled: true, Run: func() error { return WriteVSCodeTasks(cfg) }},
		{Name: StepLaunchClaude, Enabled: true, Run: func() error { return rt.Sessions.RestoreAll() }},
	}

	// start-tunnel: present only when the tunnel capability is enabled; it runs during setup
	// only if autoStart, otherwise it is reported skipped (started later via the API). A
	// login_required outcome is not a failure.
	if cfg.TunnelEnabled() {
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
