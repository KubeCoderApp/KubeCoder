package setup

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudemd"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/fleetmcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/mcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// mcpServerKey is the fixed ~/.claude.json mcpServers entry key for the worker's localhost MCP
// server. It is byte-identical for every pod so the merge stays idempotent on the shared home.
const mcpServerKey = "kubecoder-worker"

// mergeMCPServer folds the worker's localhost MCP-server registration into the ~/.claude.json
// mcpServers map (the read-modify-write merge), preserving the operator's existing MCP config and
// every other key (the map[string]any merge-site rule). The entry is a Streamable HTTP MCP server
// pointing at the loopback MCP URL, carrying the calling-session identity header under the shared
// mcp.HeaderSessionName constant (the SAME key the handlers read — never a repeated literal) with
// the default-expansion value ${KUBECODER_SESSION_NAME:-}, which Claude expands from the variable
// the launch command exports into every tmux session's shell. Byte-identical per pod → the merge is
// idempotent and a freshly launched in-pod Claude discovers the tools with no operator action.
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
// sessionId/cwd Claude assigns, a timestamp, and the hook input's `source`, which is how the daemon
// tells a claude started inside the session from the one it launched) and POSTs it over loopback HTTP to the
// worker's localhost report endpoint (reportURL), so the daemon folds the authoritative id + cwd +
// timestamp into the registry and --resumes it after a pod restart (D041). The POST is best-effort
// with a bounded ~5s total retry (to absorb a not-yet-bound listener or a transient blip): on
// exhaustion it logs to stderr and exits 0 so Claude's SessionStart is never blocked. It is also a
// no-op (exit 0 before reading stdin) when $KUBECODER_SESSION_NAME is unset or empty: the hook is
// registered for every Claude run in the dev container, so a run the worker did not launch — an
// operator's own terminal session — inherits it without a session name and has nothing to report.
// curl carries NO tight per-attempt --max-time — the handler can block on the manager mutex for up to
// the ~3s survival window during a launch, so a sub-3s timeout would abort mid-block and pile up
// redundant handler goroutines; only the TOTAL retry is bounded. This script is reproduced
// byte-for-byte (D-C).
func hookScript(reportURL string) string {
	return fmt.Sprintf(`#!/bin/sh
set -eu
[ -n "${KUBECODER_SESSION_NAME:-}" ] || exit 0
input="$(cat)"
ts="$(date -u +%%Y-%%m-%%dT%%H:%%M:%%SZ)"
report="$(printf '%%s' "$input" | jq -c --arg name "$KUBECODER_SESSION_NAME" --arg ts "$ts" '{
  name: $name,
  sessionId: .session_id,
  cwd: .cwd,
  lastActivityAt: $ts,
  source: .source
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

// turnBoundaryHooks are the Claude Code hook events that bracket one turn of an interactive session:
// UserPromptSubmit (the prompt has landed in the transcript) and Stop (the model's answer is
// complete). Both run activityHookScript, so a title or lastActivityAt move is pushed within one turn
// boundary rather than waiting for a consumer to ask. The per-tool events (PreToolUse/PostToolUse)
// are deliberately absent: they fire many times inside a single turn and would poke per tool call.
// A HEADLESS session's claude inherits the managed hooks but not $KUBECODER_SESSION_NAME — the worker
// injects that into the tmux session environment alone (BuildClaudeCommand below) — so these hooks
// no-op there and the engine's own in-process turn signal stays the headless kind's only path.
var turnBoundaryHooks = []string{"UserPromptSubmit", "Stop"}

// activityHookScript is the turn-boundary hook: it POSTs an empty body to the worker's localhost
// activity route (activityURL), which fires the payload-less status-changed poke so the controller
// re-reads GET /status. It carries and folds NOTHING — both values a turn moves (the display title
// and lastActivityAt) are derived per call from the transcript Claude has just appended to, so the
// hook only has to say that a boundary happened. It never reads stdin: the hook input carries
// nothing it needs.
//
// It shares the SessionStart hook's discipline: a no-op (exit 0) when $KUBECODER_SESSION_NAME is
// unset or empty — every Claude run in the dev container inherits the managed hooks, so an
// operator's own `claude` runs it without a session name and has nothing to signal — and
// best-effort with the same bounded ~5s retry, exiting 0 on exhaustion so a turn is never blocked.
// The script is pinned byte-for-byte by testdata/signal_activity.sh.golden.
func activityHookScript(activityURL string) string {
	return fmt.Sprintf(`#!/bin/sh
set -eu
[ -n "${KUBECODER_SESSION_NAME:-}" ] || exit 0
i=0
while [ "$i" -lt 5 ]; do
  if curl -fsS -X POST "%s"; then
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done
echo "could not signal session activity to worker" >&2
exit 0
`, activityURL)
}

// claudeMdContext maps the loaded config onto the template's variables. The manual's address is
// not among them: KUBECODER_MANUAL_URL is no mode's `Config` field (docs/config-input.md), so the
// preamble reads it here, where it renders, as the `kc` help footer's renderers do.
func claudeMdContext(cfg *config.Config) claudemd.Context {
	autoStart := cfg.Env.CodeTunnel != nil && cfg.Env.CodeTunnel.AutoStart
	kubeconfigs := make([]claudemd.Kubeconfig, len(cfg.Env.Kubeconfigs))
	for i, entry := range cfg.Env.Kubeconfigs {
		kubeconfigs[i] = claudemd.Kubeconfig{File: entry.File, Description: entry.Description}
	}
	return claudemd.Context{
		EnvId:               cfg.Env.EnvId,
		Cwd:                 cfg.Env.Cwd,
		GithubLevel:         string(cfg.Env.Github.Level),
		CodeTunnelAutoStart: autoStart,
		Kubeconfigs:         kubeconfigs,
		ImageBuilder:        cfg.Env.ImageBuilder,
		FleetAdmin:          cfg.Env.FleetAdmin,
		ManualURL:           os.Getenv(manual.EnvVar),
	}
}

// managedSettingsFile is the file name of Claude Code's Linux managed-settings scope, written into
// the container-local ManagedClaudeMdDir beside the per-env CLAUDE.md (D137). `hooks` is a
// list-type settings key: entries from every scope merge additively instead of the highest scope
// winning, so the worker's registrations ADD to an operator's own hooks in shared-home
// settings.json rather than replacing them. Verified on Claude Code 2.1.250: a managed hook and a
// user hook on one event both fire, neither blocking the other.
const managedSettingsFile = "managed-settings.json"

// sessionHookFile and activityHookFile are the two hook scripts' names. The render writes them into
// ManagedClaudeMdDir beside the settings that register them; workers before that wrote them under
// ~/.claude/kubecoder/ on the shared home, under the same names.
const (
	sessionHookFile  = "record_session.sh"
	activityHookFile = "signal_activity.sh"
)

// policyOutcomeFile is where the render mode leaves its outcome in ManagedClaudeMdDir, and where
// the daemon's render-claude-md step reads it.
const policyOutcomeFile = "render-outcome.json"

// policyOutcome is policyOutcomeFile's content: whether the render succeeded, and its error when it
// did not.
type policyOutcome struct {
	Rendered bool   `json:"rendered"`
	Error    string `json:"error"`
}

// writeManagedSettings writes the worker's three hook registrations — the SessionStart reporter
// (D041) and the turn-boundary signaller on both turn events — into the container-local managed
// settings file. That directory is a per-pod emptyDir the render is the only writer of, so the file
// is written whole rather than merged, and no hook registration reaches the fleet-shared home at
// all.
func writeManagedSettings(path, hookPath, activityPath string) error {
	hooks := map[string]any{"SessionStart": hookRegistration(hookPath)}
	for _, event := range turnBoundaryHooks {
		hooks[event] = hookRegistration(activityPath)
	}
	return atomicWriteJSON(path, map[string]any{"hooks": hooks}, 0o644)
}

// writeFleetMCPConfig writes the `fleetAdmin` registration into the container-local managed dir —
// whole, like the managed settings beside it, and only in an environment the controller granted the
// capability. The endpoint is read from the pod variable the controller projects; the bearer stays
// a ${VAR} reference the file never resolves.
func writeFleetMCPConfig(cfg *config.Config) error {
	path := fleetmcp.ConfigPath(cfg)
	if path == "" {
		return nil
	}
	return atomicWriteJSON(path, fleetmcp.Registration(os.Getenv(fleetmcp.URLEnvVar)), 0o644)
}

// writeClaudeSettings writes ~/.claude/settings.json: the skipDangerousModePermissionPrompt flag,
// merged into any existing settings, and prunes the registrations of the worker's own hook scripts
// (workerScripts) that earlier workers wrote here. The shared home outlives the pod and carries
// them in every environment, so leaving them would double-fire every hook beside the managed copy.
// It routes through the shared UNLOCKED atomicWriteJSON primitive at 0644 and keeps a PERMISSIVE
// read: settings.json is worker-owned idempotent content and, unlike ~/.claude.json, Claude Code
// holds NO lock on it (D138 scope — the interop lock is ~/.claude.json-only), so a parse error
// simply regenerates from scratch and the write never acquires the Claude lock.
func writeClaudeSettings(settingsPath string, workerScripts ...string) error {
	data := map[string]any{}
	if b, err := os.ReadFile(settingsPath); err == nil {
		// Permissive: a parse error (or a `null` body) regenerates from an empty object.
		if err := json.Unmarshal(b, &data); err != nil || data == nil {
			data = map[string]any{}
		}
	}
	pruneWorkerHooks(data, workerScripts)
	data["skipDangerousModePermissionPrompt"] = true
	return atomicWriteJSON(settingsPath, data, 0o644)
}

// pruneWorkerHooks drops every hook entry whose command is one of the worker's own hook scripts from
// a decoded settings object, dropping a group and then an event key that empties out, and the hooks
// map itself when nothing survives. Every entry the worker did not write — an operator's own, on the
// same event or another — keeps its place.
func pruneWorkerHooks(data map[string]any, workerScripts []string) {
	hooks, ok := data["hooks"].(map[string]any)
	if !ok {
		return
	}
	owned := map[string]bool{}
	for _, script := range workerScripts {
		owned[script] = true
	}
	for event, value := range hooks {
		groups, ok := value.([]any)
		if !ok {
			continue
		}
		keptGroups := make([]any, 0, len(groups))
		for _, g := range groups {
			group, ok := g.(map[string]any)
			if !ok {
				keptGroups = append(keptGroups, g)
				continue
			}
			entries, ok := group["hooks"].([]any)
			if !ok {
				keptGroups = append(keptGroups, g)
				continue
			}
			keptEntries := make([]any, 0, len(entries))
			for _, e := range entries {
				if entry, ok := e.(map[string]any); ok {
					if command, _ := entry["command"].(string); owned[command] {
						continue
					}
				}
				keptEntries = append(keptEntries, e)
			}
			if len(keptEntries) == 0 {
				continue
			}
			group["hooks"] = keptEntries
			keptGroups = append(keptGroups, group)
		}
		if len(keptGroups) == 0 {
			delete(hooks, event)
			continue
		}
		hooks[event] = keptGroups
	}
	if len(hooks) == 0 {
		delete(data, "hooks")
	}
}

// hookRegistration builds one hook-event value: a single matcher-less group running the script at
// path. Byte-identical per pod, so both settings writes stay idempotent.
func hookRegistration(path string) []any {
	return []any{
		map[string]any{
			"hooks": []any{
				map[string]any{"type": "command", "command": path},
			},
		},
	}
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

// RenderPolicy writes the managed policy into cfg.ManagedClaudeMdDir (D137): the per-env preamble
// as CLAUDE.md, both hook scripts (0755) — the SessionStart reporter and the turn-boundary
// signaller — the managed settings that register those scripts on their three events, and the
// `fleetAdmin` MCP registration in a granted environment. Each file is written whole, over whatever
// an earlier render left. It reads nothing but cfg.Env and the pod variables KUBECODER_MANUAL_URL
// and KUBECODER_MCP_URL, and writes nowhere else.
func RenderPolicy(cfg *config.Config) error {
	dir := cfg.ManagedClaudeMdDir
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	rendered, err := claudemd.Render(claudeMdContext(cfg))
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(dir, "CLAUDE.md"), []byte(rendered), 0o644); err != nil {
		return err
	}

	hookPath := filepath.Join(dir, sessionHookFile)
	if err := writeHookScript(hookPath, hookScript(session.ReportURL)); err != nil {
		return err
	}
	activityPath := filepath.Join(dir, activityHookFile)
	if err := writeHookScript(activityPath, activityHookScript(session.ActivityURL)); err != nil {
		return err
	}
	if err := writeManagedSettings(filepath.Join(dir, managedSettingsFile), hookPath, activityPath); err != nil {
		return err
	}
	return writeFleetMCPConfig(cfg)
}

// writeHookScript writes one hook script, executable. The chmod is what makes a script an earlier
// render left carry the mode too: WriteFile applies its mode only to a file it creates.
func writeHookScript(path, script string) error {
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		return err
	}
	return os.Chmod(path, 0o755)
}

// RunPolicyRender is the render mode's whole run: it loads the config from environ, renders the
// managed policy into dir (RenderPolicy) and records the outcome there for the daemon's
// render-claude-md step (InstallClaude), saying on out what it did. A failed render is an outcome it
// records, never a failure of the run: the mode is an init container's command, and a failing init
// container is restarted and holds the pod in its init phase, where no worker serves the /readyz
// the failure is reported on.
func RunPolicyRender(dir string, environ map[string]string, out io.Writer) {
	err := renderPolicyInto(dir, environ)
	if err != nil {
		fmt.Fprintf(out, "managed policy render failed: %v\n", err)
	} else {
		fmt.Fprintf(out, "rendered the managed policy into %s\n", dir)
	}
	if werr := writePolicyOutcome(dir, err); werr != nil {
		fmt.Fprintf(out, "could not record the render outcome: %v\n", werr)
	}
}

// renderPolicyInto drops the outcome an earlier run left in dir, then renders. The emptyDir keeps
// its contents when the pod's sandbox is recreated and the init container runs again, so without
// the removal a run that can record nothing would leave the earlier run's outcome standing for it.
func renderPolicyInto(dir string, environ map[string]string) error {
	if err := os.Remove(filepath.Join(dir, policyOutcomeFile)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	cfg, err := config.Load(environ)
	if err != nil {
		return err
	}
	cfg.ManagedClaudeMdDir = dir
	return RenderPolicy(cfg)
}

// writePolicyOutcome records a render's result in dir, atomically.
func writePolicyOutcome(dir string, renderErr error) error {
	outcome := map[string]any{"rendered": renderErr == nil}
	if renderErr != nil {
		outcome["error"] = renderErr.Error()
	}
	return atomicWriteJSON(filepath.Join(dir, policyOutcomeFile), outcome, 0o644)
}

// readPolicyOutcome is the daemon's side of the hand-off: nil when the render recorded success, the
// render's own error when it recorded a failure, and an error naming the missing or unreadable
// outcome when it recorded nothing. It only reads, so it works through a read-only mount of dir.
func readPolicyOutcome(dir string) error {
	path := filepath.Join(dir, policyOutcomeFile)
	raw, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("the managed policy render left no outcome: %w", err)
	}
	var outcome policyOutcome
	if err := json.Unmarshal(raw, &outcome); err != nil {
		return fmt.Errorf("decode the managed policy render outcome %s: %w", path, err)
	}
	if !outcome.Rendered {
		return errors.New(outcome.Error)
	}
	return nil
}

// InstallClaude is the daemon's render-claude-md step. It seeds the launcher config (best-effort —
// D138), merges ~/.claude/settings.json, and reports the outcome of the managed policy render that
// ran before this container started (RunPolicyRender). The seed never gates readiness; the settings
// write and the render's outcome gate /readyz. It writes nothing into ManagedClaudeMdDir.
//
// The hook scripts workers before the render mode wrote under ~/.claude/kubecoder/ are named only
// to prune their registrations from settings.json. The files stay: the home is shared, and a pod
// still on such a worker registers and runs them from there.
func InstallClaude(cfg *config.Config) error {
	SeedLauncherConfig(cfg)

	claudeDir := filepath.Join(cfg.Home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		return err
	}
	formerHooks := filepath.Join(claudeDir, "kubecoder")
	if err := writeClaudeSettings(
		filepath.Join(claudeDir, "settings.json"),
		filepath.Join(formerHooks, sessionHookFile),
		filepath.Join(formerHooks, activityHookFile),
	); err != nil {
		return err
	}

	if err := readPolicyOutcome(cfg.ManagedClaudeMdDir); err != nil {
		return err
	}
	slog.Info("wrote settings; the managed policy is rendered", "claudeMdDir", cfg.ManagedClaudeMdDir, "claudeDir", claudeDir)
	return nil
}

// BuildClaudeCommand builds the tmux command that launches (or resumes) the named Claude
// session in the resolved absolute cwd. The cwd is the launch cd target used VERBATIM (no
// WorkRoot join — the manager resolved it; D081). The session name is both the tmux session name
// and the value the inner command exports as $KUBECODER_SESSION_NAME, so each session's hook keys
// its started-session report by its own name regardless of the tmux server's global environment.
//
// nudge appends its wording (Nudge.Wording) as the resumed session's positional prompt, which Claude
// SUBMITS as a user turn (measured) rather than leaving in the composer — so the model reads it as
// its next turn. It is honoured on a RESUME only: a fresh launch has no transcript to carry on from.
//
// initialPrompt is the create path's mirror image: a caller-supplied first instruction, appended as
// that SAME positional prompt so the model reads it as the session's first user turn. It is honoured
// on a FRESH launch only — a resume's positional prompt is the nudge's — so the two can never both
// reach one argv. Empty means no prompt, on either path.
//
// mcpConfig is the `fleetAdmin` registration a granted environment launches with (fleetmcp.ConfigPath),
// empty everywhere else. It leads the flags and only flags follow it: `--mcp-config` is variadic, so
// a following argv entry that is not a flag is swallowed as a second config — which is what the
// positional prompt this line can end with would be.
func BuildClaudeCommand(name, sessionID, cwd string, nudge session.Nudge, initialPrompt, mcpConfig string) []string {
	fleet := ""
	if mcpConfig != "" {
		fleet = "--mcp-config " + shellQuote(mcpConfig) + " "
	}
	claude := "claude " + fleet + "--dangerously-skip-permissions"
	if sessionID != "" {
		claude = fmt.Sprintf("claude %s--resume %s --dangerously-skip-permissions", fleet, shellQuote(sessionID))
		if text := nudge.Wording(); text != "" {
			claude += " " + shellQuote(text)
		}
	} else if initialPrompt != "" {
		claude += " " + shellQuote(initialPrompt)
	}
	inner := fmt.Sprintf("export %s=%s && cd %s && exec %s",
		session.EnvVarSessionName, shellQuote(name), shellQuote(cwd), claude)
	// Chain two `;`-delimited tmux commands onto new-session (each `;` a standalone argv element,
	// tmux's command separator; wexec runs tmux directly, no shell) so the server created for this
	// session propagates Claude's #T pane title to the attached terminal: set-titles on enables
	// title setting, set-titles-string #T makes the outer title exactly the pane title Claude sets
	// via OSC. Global (-g) so it holds regardless of any operator ~/.tmux.conf (WK-02). The third
	// link registers attachTitleHook. The inner bash -lc command stays at index 7; the chain trails it.
	return []string{
		"tmux", "new-session", "-d", "-s", name, "bash", "-lc", inner,
		";", "set-option", "-g", "set-titles", "on",
		";", "set-option", "-g", "set-titles-string", "#T",
		";", "set-hook", "-g", "client-attached", attachTitleHook,
	}
}

// attachTitle is the title every attaching client is shown first. VS Code renders a terminal tab
// as its process name (`tmux`) and ignores OSC titles, except that an OSC title matching
// /claude\s*code/i marks the terminal as an agent CLI for good, after which every later OSC title
// shows. A fresh Claude announces itself as "✳ Claude Code" and so unlocks its tab; a resumed one
// only ever sends its session name, so without this its tab stays `tmux` for the panel's life.
const attachTitle = "Claude Code"

// attachTitleHook shows attachTitle to the session a client attaches to, then unsets the override
// a second later so the session falls back to the global #T and the client receives the pane's
// real title. Both commands act on the hook's own session, so no other session's clients see it.
const attachTitleHook = "set-option set-titles-string '" + attachTitle + "' ; " +
	"run-shell -b -d 1 -C 'set-option -u set-titles-string'"
