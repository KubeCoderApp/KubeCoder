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
// so Claude's SessionStart is never blocked. curl carries NO tight per-attempt --max-time — the
// handler can block on the manager mutex for up to the ~3s survival window during a launch, so a
// sub-3s timeout would abort mid-block and pile up redundant handler goroutines; only the TOTAL
// retry is bounded. This script is reproduced byte-for-byte (D-C).
func hookScript(reportURL string) string {
	return fmt.Sprintf(`#!/bin/sh
set -eu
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
	var facts []string
	if cfg.Env.Preamble != nil {
		facts = cfg.Env.Preamble.Facts
	}
	return claudemd.Context{
		EnvId:               cfg.Env.EnvId,
		Cwd:                 cfg.Env.Cwd,
		GithubLevel:         string(cfg.Env.Github.Level),
		CodeTunnelAutoStart: autoStart,
		Facts:               facts,
		KubeDevWrite:        cfg.Env.KubeDevWrite,
		KubePrdWrite:        cfg.Env.KubePrdWrite,
	}
}

// readJSONObject reads path into a map, swallowing not-found / parse errors into an empty
// object (matching the Python json.JSONDecodeError handling).
func readJSONObject(path string) map[string]any {
	data, err := os.ReadFile(path)
	if err != nil {
		return map[string]any{}
	}
	var m map[string]any
	if err := json.Unmarshal(data, &m); err != nil || m == nil {
		return map[string]any{}
	}
	return m
}

func writeJSONObject(path string, data map[string]any) error {
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	out = append(out, '\n')
	return os.WriteFile(path, out, 0o644)
}

// writeClaudeSettings writes ~/.claude/settings.json: the SessionStart hook (D041) + the
// skipDangerousModePermissionPrompt flag, merging into any existing settings.
func writeClaudeSettings(settingsPath, hookPath string) error {
	data := readJSONObject(settingsPath)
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
	return writeJSONObject(settingsPath, data)
}

// SeedLauncherConfig merges the unattended-launch flags into ~/.claude.json so Claude
// launches fully unattended (D041), preserving the operator's MCP config + every existing
// entry (D061). It is a per-start merge, never an overwrite.
func SeedLauncherConfig(cfg *config.Config) error {
	path := filepath.Join(cfg.Home, ".claude.json")
	data := readJSONObject(path)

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

	if err := writeJSONObject(path, data); err != nil {
		return err
	}
	slog.Info("seeded launcher config for unattended launch", "path", path)
	return nil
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
// (V21). It is an idempotent read-modify-write merge mirroring SeedLauncherConfig, preserving
// every other key (the map[string]any merge-site rule). It is keyed by the cwd the manager passes
// down so the seam stays entirely in the setup package — the session package never imports setup.
func SeedProjectTrust(cfg *config.Config, cwd string) error {
	path := filepath.Join(cfg.Home, ".claude.json")
	data := readJSONObject(path)
	seedProjectTrustInto(data, cwd)
	if err := writeJSONObject(path, data); err != nil {
		return err
	}
	slog.Info("seeded project trust", "cwd", cwd)
	return nil
}

// RenderAndInstallClaude seeds the launcher config, renders ~/.claude/CLAUDE.md, writes the
// SessionStart hook script (0755), and merges settings.json.
func RenderAndInstallClaude(cfg *config.Config) error {
	if err := SeedLauncherConfig(cfg); err != nil {
		return err
	}

	claudeDir := filepath.Join(cfg.Home, ".claude")
	if err := os.MkdirAll(filepath.Join(claudeDir, "kubecoder"), 0o755); err != nil {
		return err
	}

	rendered, err := claudemd.Render(claudeMdContext(cfg))
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "CLAUDE.md"), []byte(rendered), 0o644); err != nil {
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
	slog.Info("rendered CLAUDE.md + wrote settings", "dir", claudeDir)
	return nil
}

// titlePassthroughArgs builds the tmux argv TAIL that configures per-session title passthrough for
// name (WK-02/#99): `set-titles on` alone leaves `set-titles-string` at tmux's own default
// (`#S:#I:#W`, the session:window format) — tmux's OWN label, not the running program's. Pointing
// `set-titles-string` at `#T` (the pane-title format token, populated from the OSC/`ESC]2;`
// title-setting sequence Claude Code emits) is what makes the outer terminal show Claude's actual
// title. Both options are chained onto the SAME tmux invocation that creates the session via a bare
// ";" argv token (tmux's own multi-command separator — wexec.Spec.Shell is false for this call, so
// the literal ";" reaches tmux directly, exactly like `tmux cmd1 \; cmd2` typed at a shell, with no
// shell involved here to need the backslash); tmux's sequential command execution within one
// invocation guarantees `set-option` never runs before `new-session` creates the session.
//
// Both are targeted at the PLAIN exact session name — NEVER session.TmuxTarget's "=<name>"
// exact-match form, and never `-g`/global (hotfix, live-verified against tmux 3.5a): real tmux's
// `set-option -t` REJECTS the "=" prefix ("no such session: =<name>", exit 1) — that prefix is
// honoured only by the session-lookup commands (has-session/kill-session/attach), never by
// set-option — and because these commands are chained onto the same invocation, that rejection
// failed the WHOLE `new-session` invocation, so every launch 500'd even though the session had
// already been created. The plain name is still safe against tmux's prefix-matching (#39): the
// session was just created by the preceding `new-session -s <name>`, so an exact-name match
// resolves to it and cannot cross to a same-prefix sibling like `<name>-2` — no "=" prefix is
// needed (or accepted here) to get that exactness. A session-scoped set still overrides whatever an
// operator's ~/.tmux.conf set as the server-wide default at tmux-server start — this is what "holds
// regardless of any operator ~/.tmux.conf" means concretely (precedence, not file-load order).
func titlePassthroughArgs(name string) []string {
	return []string{
		";", "set-option", "-t", name, "set-titles", "on",
		";", "set-option", "-t", name, "set-titles-string", "#T",
	}
}

// BuildClaudeCommand builds the tmux command that launches (or resumes) the named Claude
// session in the resolved absolute cwd. The cwd is the launch cd target used VERBATIM (no
// WorkRoot join — the manager resolved it; D081). The session name is both the tmux session name
// and the value the inner command exports as $KUBECODER_SESSION_NAME, so each session's hook keys
// its started-session report by its own name regardless of the tmux server's global environment.
// The returned argv also chains the tmux title-passthrough config (titlePassthroughArgs, WK-02) onto
// the SAME invocation, so <inner> sits at the FIXED index 7 (tmux=0, new-session=1, -d=2, -s=3,
// name=4, bash=5, -lc=6, inner=7) rather than the trailing element.
func BuildClaudeCommand(name, sessionID, cwd string) []string {
	claude := "claude --dangerously-skip-permissions"
	if sessionID != "" {
		claude = fmt.Sprintf("claude --resume %s --dangerously-skip-permissions", shellQuote(sessionID))
	}
	inner := fmt.Sprintf("export %s=%s && cd %s && exec %s",
		session.EnvVarSessionName, shellQuote(name), shellQuote(cwd), claude)
	cmd := []string{"tmux", "new-session", "-d", "-s", name, "bash", "-lc", inner}
	return append(cmd, titlePassthroughArgs(name)...)
}
