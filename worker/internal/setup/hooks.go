package setup

import (
	"fmt"
	"log/slog"
	"os"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

// RunSetupHooks runs the manifest's setup commands in the env's launch cwd. An empty list
// is a no-op; a missing cwd or any non-zero exit fails the step (blocking readiness).
func RunSetupHooks(cfg *config.Config, runner wexec.Runner) error {
	commands := cfg.Env.Setup
	if len(commands) == 0 {
		slog.Info("no setup hooks")
		return nil
	}

	cwd := cfg.LaunchCwd()
	info, err := os.Stat(cwd)
	if err != nil || !info.IsDir() {
		return fmt.Errorf("cwd %s does not exist (controller clone missing?)", cwd)
	}

	env := gitEnv(cfg)
	for _, command := range commands {
		if err := runner.Run(wexec.Spec{Args: []string{command}, Cwd: cwd, Env: env, Shell: true}); err != nil {
			return err
		}
	}
	return nil
}
