// Package setup holds the per-env startup setup steps (worker.md R2, post-D045 — no clone
// step): github-auth, render-claude-md, launch-claude, and (tunnel-only) retain-vscode-server +
// start-tunnel. BuildSteps assembles the ordered gating list. The apt+setup-command sequence
// runs separately as an advisory background phase (advisory.go) that never gates readiness.
package setup

import (
	"log/slog"
	"os"
	"path/filepath"
	"strings"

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

// configHas reports whether the global git config key already holds exactly want. It reads via
// `git config --global --get <key>`, which exits 1 (→ a non-nil Run error) when the key is absent
// (D1.3) — that read error is the "write needed" signal, NOT a step failure. A present value is
// trimmed and compared to want. This gates the corresponding `git config --global` write so the
// step issues zero writes (and so never acquires ~/.gitconfig.lock) when the config is already
// current (WK-01/WK-02 / D109).
func configHas(runner wexec.Runner, env []string, key, want string) bool {
	out, err := runner.Run(wexec.Spec{Args: []string{"git", "config", "--global", "--get", key}, Env: env})
	if err != nil {
		return false
	}
	return strings.TrimSpace(out) == want
}

// safeDirectoryHasWildcard reports whether the global `safe.directory` list already contains the
// exact value `*`. It MUST use `--get-all` and test MEMBERSHIP across the (possibly multiple)
// returned lines — a single-value `--get` would misread the multi-value case and re-issue the
// `--replace-all` write every start, re-taking ~/.gitconfig.lock and defeating WK-01/WK-02 (D1.2).
func safeDirectoryHasWildcard(runner wexec.Runner, env []string) bool {
	out, err := runner.Run(wexec.Spec{Args: []string{"git", "config", "--global", "--get-all", "safe.directory"}, Env: env})
	if err != nil {
		return false
	}
	for _, line := range strings.Split(out, "\n") {
		if strings.TrimSpace(line) == "*" {
			return true
		}
	}
	return false
}

// WireGithubAuth wires git config (safe.directory=*, user identity) and, when a token is
// present (level rw), a credential store at mode 0600; it is a no-op (identity only) for
// level none / no token. It installs whatever GH_TOKEN it is given and does not branch on
// the level beyond the none / no-token short-circuit.
//
// Each of the four `git config --global` writes is read-before-write (D109): the value is read
// first and the write is issued only when the setting is absent or differs from the desired value,
// so a steady-state shared home issues zero writes and never acquires ~/.gitconfig.lock — a
// stranded lock from a prior interrupted write therefore no longer blocks the step. The
// `~/.git-credentials` write stays UNCONDITIONAL (D1.1): it takes no lock and rewriting it absorbs
// a rotated token.
func WireGithubAuth(cfg *config.Config, runner wexec.Runner) error {
	if err := os.MkdirAll(cfg.Home, 0o755); err != nil {
		return err
	}
	env := gitEnv(cfg)

	userName := envOr("GIT_USER_NAME", defaultGitUserName)
	userEmail := envOr("GIT_USER_EMAIL", defaultGitUserEmail)

	if !safeDirectoryHasWildcard(runner, env) {
		if _, err := runner.Run(wexec.Spec{
			Args: []string{"git", "config", "--global", "--replace-all", "safe.directory", "*"},
			Env:  env,
		}); err != nil {
			return err
		}
	}
	for _, kv := range []struct{ key, value string }{
		{"user.name", userName},
		{"user.email", userEmail},
	} {
		if configHas(runner, env, kv.key, kv.value) {
			continue
		}
		if _, err := runner.Run(wexec.Spec{
			Args: []string{"git", "config", "--global", kv.key, kv.value},
			Env:  env,
		}); err != nil {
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
	if !configHas(runner, env, "credential.helper", "store") {
		if _, err := runner.Run(wexec.Spec{
			Args: []string{"git", "config", "--global", "credential.helper", "store"},
			Env:  env,
		}); err != nil {
			return err
		}
	}
	slog.Info("github: credential store wired", "level", string(level))
	return nil
}
