// Package setup holds the per-env startup setup steps (worker.md R2, post-D045 — no clone
// step): github-auth, render-claude-md, launch-claude, and (tunnel-only) retain-vscode-server +
// start-tunnel. BuildSteps assembles the ordered gating list. The advisory setup sequence
// runs separately as an advisory background phase (advisory.go) that never gates readiness.
package setup

import (
	"errors"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

const (
	defaultGitUserName  = "KubeCoder"
	defaultGitUserEmail = "kubecoder@homelab.local"

	// pycacheIgnore is the bytecode cache a Python gate run leaves in a checkout; untracked, it
	// dirties the tree a run loop checks before it dispatches.
	pycacheIgnore = "__pycache__/"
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

// globalIgnorePath is git's default global excludes file under home. A core.excludesFile set
// elsewhere is not followed.
func globalIgnorePath(home string) string {
	return filepath.Join(home, ".config", "git", "ignore")
}

// ensureIgnoreLine appends line to the excludes file at path unless a line of it already reads
// line, creating the file and its directory when absent. It only appends: the lines already there
// — Claude Code keeps its own in this file — stay as they are, and a present line means no write.
func ensureIgnoreLine(path, line string) error {
	data, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	for _, l := range strings.Split(string(data), "\n") {
		if strings.TrimSpace(l) == line {
			return nil
		}
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	entry := line + "\n"
	if len(data) > 0 && data[len(data)-1] != '\n' {
		entry = "\n" + entry
	}
	_, err = f.WriteString(entry)
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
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
//
// It also keeps __pycache__/ in git's default global excludes file, best-effort: a failure is
// logged and never fails the step.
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

	ignore := globalIgnorePath(cfg.Home)
	if err := ensureIgnoreLine(ignore, pycacheIgnore); err != nil {
		slog.Warn("github: global git ignore not updated", "path", ignore, "error", err)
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
