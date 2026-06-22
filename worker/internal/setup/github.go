// Package setup holds the per-env startup setup steps (worker.md R2, post-D045 — no clone
// step): github-auth, render-claude-md, launch-claude, and (tunnel-only) retain-vscode-server +
// start-tunnel. BuildSteps assembles the ordered gating list. The apt+setup-command sequence
// runs separately as an advisory background phase (advisory.go) that never gates readiness.
package setup

import (
	"log/slog"
	"os"
	"path/filepath"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

const (
	defaultGitUserName  = "KubeCoder"
	defaultGitUserEmail = "kubecoder@homelab.local"
)

// gitEnv returns the process env with HOME overridden so `git config --global` and the
// credential store land under the env's home.
func gitEnv(cfg *config.Config) []string {
	out := make([]string, 0, len(os.Environ())+1)
	for _, kv := range os.Environ() {
		if len(kv) >= 5 && kv[:5] == "HOME=" {
			continue
		}
		out = append(out, kv)
	}
	return append(out, "HOME="+cfg.Home)
}

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

// WireGithubAuth wires git config (safe.directory=*, user identity) and, when a token is
// present (level rw), a credential store at mode 0600; it is a no-op (identity only) for
// level none / no token. It installs whatever GH_TOKEN it is given and does not branch on
// the level beyond the none / no-token short-circuit.
func WireGithubAuth(cfg *config.Config, runner wexec.Runner) error {
	if err := os.MkdirAll(cfg.Home, 0o755); err != nil {
		return err
	}
	env := gitEnv(cfg)

	userName := envOr("GIT_USER_NAME", defaultGitUserName)
	userEmail := envOr("GIT_USER_EMAIL", defaultGitUserEmail)
	for _, args := range [][]string{
		{"git", "config", "--global", "--replace-all", "safe.directory", "*"},
		{"git", "config", "--global", "user.name", userName},
		{"git", "config", "--global", "user.email", userEmail},
	} {
		if _, err := runner.Run(wexec.Spec{Args: args, Env: env}); err != nil {
			return err
		}
	}

	level := cfg.Env.Github.Level
	if level == contracts.GithubLevelNone || cfg.GhToken == "" {
		slog.Info("github: no push/pull token wired", "level", string(level))
		return nil
	}

	creds := filepath.Join(cfg.Home, ".git-credentials")
	content := "https://x-access-token:" + cfg.GhToken + "@github.com\n"
	if err := os.WriteFile(creds, []byte(content), 0o600); err != nil {
		return err
	}
	if err := os.Chmod(creds, 0o600); err != nil {
		return err
	}
	if _, err := runner.Run(wexec.Spec{
		Args: []string{"git", "config", "--global", "credential.helper", "store"},
		Env:  env,
	}); err != nil {
		return err
	}
	slog.Info("github: credential store wired", "level", string(level))
	return nil
}
