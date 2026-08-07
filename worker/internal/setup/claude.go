package setup

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"

	"github.com/pvginkel/KubeCoder/worker/internal/claudemd"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// mcpServerKey is the fixed ~/.claude.json mcpServers entry key for the worker's localhost MCP
// server. It is byte-identical for every pod so the merge stays idempotent on the shared home.
const mcpServerKey = "kubecoder-worker"

// mergeMCPServer folds the worker's localhost MCP-server registration into the ~/.claude.json
// mcpServers map (the read-modify-write merge), preserving the operator's existing MCP config and
// every other key (the map[string]any merge-site rule). The entry is a Streamable HTTP MCP server
// pointing at the loopback MCP URL, carrying the calling-session header under the shared
// mcp.HeaderSessionName constant (the SAME key the clear handler reads — never a repeated literal)
// with the default-expansion value ${KUBECODER_SESSION_NAME:-}. Byte-identical per pod → the
// merge is idempotent and a freshly launched in-pod Claude discovers both tools with no operator
// action.
func mergeMCPServer(data map[string]any) {
	servers, ok := data["mcpServers"].(map[string]any)
	if !ok {
		servers = map[string]any{}
		data["mcpServers"] = servers
	}
	servers[mcpServerKey] = map[string]any{
		"type": "http",
		"url":  mcp.MCPURL,
		"headers": map[string]any{
			mcp.HeaderSessionName: "${" + session.EnvVarSessionName + ":-}",
		},
	}
}

// hookScript is the SessionStart hook: on every startup/resume it builds a started-session report
// (its name from $KUBECODER_SESSION_NAME — the name the worker injects at launch — plus the
// sessionId/cwd/source/resumedFrom Claude assigns and a timestamp) and POSTs it over loopback HTTP
// to the worker's localhost report endpoint (reportURL), so the daemon folds the authoritative id +
// cwd + timestamp into the registry and --resumes it after a pod restart (D041). resumedFrom is set
// only when Claude actually resumed. The POST is best-effort with a bounded ~5s total retry (to
// absorb a not-yet-bound listener or a transient blip): on exhaustion it logs to stderr and exits 0
// so Claude's SessionStart is never blocked. It is also a no-op (exit 0 before reading stdin) when
// $KUBECODER_SESSION_NAME is unset or empty: ~/.claude is shared home, so a Claude run the worker did
// not launch — an operator's own terminal session — inherits the hook without a session name and has
// nothing to report. curl carries NO tight per-attempt --max-time — the
// handler can block on the manager mutex for up to the ~3s survival window during a launch, so a
// sub-3s timeout would abort mid-block and pile up redundant handler goroutines; only the TOTAL
// retry is bounded. This script is reproduced byte-for-byte (D-C).
func hookScript(reportURL string) string {
	return fmt.Sprintf(`#!/bin/sh
set -eu
[ -n "${KUBECODER_SESSION_NAME:-}" ] || exit 0
input="$(cat)"
ts="$(date -u +%%Y-%%m-%%dT%%H:%%M:%%SZ)"
report="$(printf '%%s' "$input" | jq -c --arg name "$KUBECODER_SESSION_NAME" --arg ts "$ts" '{
  name: $name,
  sessionId: .session_id,
  resumedFrom: (if .source == "resume" then .session_id else null end),
  cwd: .cwd,
  source: .source,
  lastActivityAt: $ts
}')"
i=0
while [ "$i" -lt 5 ]; do
  if curl -fsS -X POST -H 'content-type: application/json' --data "$report" "%s"; then
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done
echo "could not report session to worker" >&2
exit 0
`, reportURL)
}

func claudeMdContext(cfg *config.Config) claudemd.Context {
	autoStart := cfg.Env.CodeTunnel != nil && cfg.Env.CodeTunnel.AutoStart
	return claudemd.Context{
		EnvId:               cfg.Env.EnvId,
		Cwd:                 cfg.Env.Cwd,
		GithubLevel:         string(cfg.Env.Github.Level),
		CodeTunnelAutoStart: autoStart,
		KubeDevWrite:        cfg.Env.KubeDevWrite,
		KubePrdWrite:        cfg.Env.KubePrdWrite,
		ImageBuilder:        cfg.Env.ImageBuilder,
	}
}

// writeClaudeSettings writes ~/.claude/settings.json: the SessionStart hook (D041) + the
// skipDangerousModePermissionPrompt flag, merging into any existing settings. It routes through the
// shared UNLOCKED atomicWriteJSON primitive at 0644 and keeps a PERMISSIVE read: settings.json is
// worker-owned idempotent content and, unlike ~/.claude.json, Claude Code holds NO lock on it (D138
// scope — the interop lock is ~/.claude.json-only), so a parse error simply regenerates from scratch
// and the write never acquires the Claude lock.
func writeClaudeSettings(settingsPath, hookPath string) error {
	data := map[string]any{}
	if b, err := os.ReadFile(settingsPath); err == nil {
		// Permissive: a parse error (or a `null` body) regenerates from an empty object.
		if err := json.Unmarshal(b, &data); err != nil || data == nil {
			data = map[string]any{}
		}
	}
	hooks, ok := data["hooks"].(map[string]any)
	if !ok {
		hooks = map[string]any{}
		data["hooks"] = hooks
	}
	hooks["SessionStart"] = []any{
		map[string]any{
			"hooks": []any{
				map[string]any{"type": "command", "command": hookPath},
			},
		},
	}
	data["skipDangerousModePermissionPrompt"] = true
	return atomicWriteJSON(settingsPath, data, 0o644)
}

// SeedLauncherConfig merges the unattended-launch flags into ~/.claude.json so Claude launches fully
// unattended (D041), preserving the operator's MCP config + every existing entry (D061). It is a
// per-start merge, never an overwrite, routed through the best-effort locked-atomic mergeClaudeConfig
// helper (D138): a lock-contention/corrupt/write failure is logged and skipped, never gating /readyz —
// the merge is idempotent and self-heals on the next start.
func SeedLauncherConfig(cfg *config.Config) {
	mergeClaudeConfig(cfg, defaultLockOpts, func(data map[string]any) {
		data["hasCompletedOnboarding"] = true
		if _, ok := data["theme"]; !ok {
			data["theme"] = "dark"
		}
		startups, ok := data["numStartups"].(float64)
		if !ok || startups < 1 {
			data["numStartups"] = 1
		}
		seedProjectTrustInto(data, cfg.LaunchCwd())
		mergeMCPServer(data)
	})
}

// seedProjectTrustInto folds the per-project trust flags (hasTrustDialogAccepted +
// hasCompletedProjectOnboarding) for cwd into a decoded ~/.claude.json object, creating the
// projects map / project entry as needed. Byte-identical per cwd, so the merge is idempotent. It
// is the single place the trust flags are written, shared by SeedLauncherConfig (the default cwd
// at setup time) and SeedProjectTrust (a chosen launch cwd at launch time, V21).
func seedProjectTrustInto(data map[string]any, cwd string) {
	projects, ok := data["projects"].(map[string]any)
	if !ok {
		projects = map[string]any{}
		data["projects"] = projects
	}
	project, ok := projects[cwd].(map[string]any)
	if !ok {
		project = map[string]any{}
		projects[cwd] = project
	}
	project["hasTrustDialogAccepted"] = true
	project["hasCompletedProjectOnboarding"] = true
}

// SeedProjectTrust merges the per-project trust flags for a chosen absolute launch cwd into
// ~/.claude.json so a session launched in that cwd never stalls at Claude's folder-trust dialog
// (V21). It is an idempotent merge mirroring SeedLauncherConfig, routed through the same best-effort
// locked-atomic mergeClaudeConfig helper (D138) — preserving every other key (the map[string]any
// merge-site rule). It is keyed by the cwd the manager passes down so the seam stays entirely in the
// setup package (the session package never imports setup), and is best-effort: a failure is logged
// and the launch continues.
func SeedProjectTrust(cfg *config.Config, cwd string) {
	mergeClaudeConfig(cfg, defaultLockOpts, func(data map[string]any) {
		seedProjectTrustInto(data, cwd)
	})
}

// RenderAndInstallClaude seeds the launcher config (best-effort — D138), renders the per-env preamble
// to the container-local Managed-memory path /etc/claude-code/CLAUDE.md (D137), writes the SessionStart
// hook script (0755) under ~/.claude, and merges ~/.claude/settings.json. The seed is best-effort and
// never gates readiness; the render/hook/settings writes still gate /readyz (worker-owned pod-local
// writes).
func RenderAndInstallClaude(cfg *config.Config) error {
	SeedLauncherConfig(cfg)

	claudeDir := filepath.Join(cfg.Home, ".claude")
	if err := os.MkdirAll(filepath.Join(claudeDir, "kubecoder"), 0o755); err != nil {
		return err
	}

	rendered, err := claudemd.Render(claudeMdContext(cfg))
	if err != nil {
		return err
	}
	// Relocate the per-env preamble off the shared home to Claude's container-local Managed-memory
	// dir (D137). MkdirAll is defensive — the controller mounts a per-pod emptyDir here at runtime.
	if err := os.MkdirAll(cfg.ManagedClaudeMdDir, 0o755); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(cfg.ManagedClaudeMdDir, "CLAUDE.md"), []byte(rendered), 0o644); err != nil {
		return err
	}

	hookPath := filepath.Join(claudeDir, "kubecoder", "record_session.sh")
	if err := os.WriteFile(hookPath, []byte(hookScript(session.ReportURL)), 0o755); err != nil {
		return err
	}
	if err := os.Chmod(hookPath, 0o755); err != nil {
		return err
	}

	if err := writeClaudeSettings(filepath.Join(claudeDir, "settings.json"), hookPath); err != nil {
		return err
	}
	slog.Info("rendered CLAUDE.md + wrote settings", "claudeMdDir", cfg.ManagedClaudeMdDir, "claudeDir", claudeDir)
	return nil
}

// restoreNudge is the initial prompt a RESUMED session receives when the registry says it was still
// working when the pod went down. The wording is settled by operator ruling and ships character for
// character: a model told only that it was interrupted adopts the interruption as its new task, so
// the text both removes the open question that motivates diagnosis and forbids the concrete
// behaviours outright, and points at the transcript rather than at itself. Do not reword it.
const restoreNudge = "Automated platform notice: your environment was restarted mid-task — routine infrastructure, not the operator stopping you, and not caused by your work. The cause is already known and handled; do not investigate the restart or check logs or events. Continue your original task from where the transcript leaves off."

// BuildClaudeCommand builds the tmux command that launches (or resumes) the named Claude
// session in the resolved absolute cwd. The cwd is the launch cd target used VERBATIM (no
// WorkRoot join — the manager resolved it; D081). The session name is both the tmux session name
// and the value the inner command exports as $KUBECODER_SESSION_NAME, so each session's hook keys
// its started-session report by its own name regardless of the tmux server's global environment.
//
// nudge appends restoreNudge as the resumed session's positional prompt, which Claude SUBMITS as a
// user turn (measured) rather than leaving in the composer — so the model reads it as its next turn.
// It is honoured on a RESUME only: a fresh launch has no transcript to carry on from.
func BuildClaudeCommand(name, sessionID, cwd string, nudge bool) []string {
	claude := "claude --dangerously-skip-permissions"
	if sessionID != "" {
		claude = fmt.Sprintf("claude --resume %s --dangerously-skip-permissions", shellQuote(sessionID))
		if nudge {
			claude += " " + shellQuote(restoreNudge)
		}
	}
	inner := fmt.Sprintf("export %s=%s && cd %s && exec %s",
		session.EnvVarSessionName, shellQuote(name), shellQuote(cwd), claude)
	// Chain two `;`-delimited tmux commands onto new-session (each `;` a standalone argv element,
	// tmux's command separator; wexec runs tmux directly, no shell) so the server created for this
	// session propagates Claude's #T pane title to the attached terminal: set-titles on enables
	// title setting, set-titles-string #T makes the outer title exactly the pane title Claude sets
	// via OSC. Global (-g) so it holds regardless of any operator ~/.tmux.conf (WK-02). The inner
	// bash -lc command stays at index 7; the chain trails it.
	return []string{
		"tmux", "new-session", "-d", "-s", name, "bash", "-lc", inner,
		";", "set-option", "-g", "set-titles", "on",
		";", "set-option", "-g", "set-titles-string", "#T",
	}
}
