package setup

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

func TestRenderWritesClaudeMdHookAndSettings(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	md, err := os.ReadFile(filepath.Join(home, ".claude", "CLAUDE.md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(md), cfg.Env.EnvId) {
		t.Errorf("CLAUDE.md missing env id")
	}

	hookPath := filepath.Join(home, ".claude", "kubecoder", "record_session.sh")
	info, err := os.Stat(hookPath)
	if err != nil {
		t.Fatalf("hook script missing: %v", err)
	}
	if info.Mode().Perm()&0o111 == 0 {
		t.Errorf("hook script not executable: %v", info.Mode().Perm())
	}

	settings := readJSON(t, filepath.Join(home, ".claude", "settings.json"))
	entry := settings["hooks"].(map[string]any)["SessionStart"].([]any)[0].(map[string]any)["hooks"].([]any)[0].(map[string]any)
	if entry["type"] != "command" {
		t.Errorf("hook type = %v, want command", entry["type"])
	}
	if entry["command"] != hookPath {
		t.Errorf("hook command = %v, want %q", entry["command"], hookPath)
	}
	if settings["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("skipDangerousModePermissionPrompt = %v, want true", settings["skipDangerousModePermissionPrompt"])
	}
}

func TestRenderMergesExistingSettings(t *testing.T) {
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), []byte(`{"theme":"dark"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := RenderAndInstallClaude(cfg); err != nil {
		t.Fatalf("RenderAndInstallClaude: %v", err)
	}

	merged := readJSON(t, filepath.Join(claudeDir, "settings.json"))
	if merged["theme"] != "dark" {
		t.Errorf("theme not preserved: %v", merged["theme"])
	}
	if _, ok := merged["hooks"].(map[string]any)["SessionStart"]; !ok {
		t.Errorf("SessionStart not added")
	}
}

func TestSeedLauncherConfigWritesUnattendedFlags(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home}) // cwd "proj" -> /work/proj
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("SeedLauncherConfig: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	if data["hasCompletedOnboarding"] != true {
		t.Errorf("hasCompletedOnboarding = %v", data["hasCompletedOnboarding"])
	}
	if data["theme"] == nil || data["theme"] == "" {
		t.Errorf("theme not set")
	}
	if n, _ := data["numStartups"].(float64); n < 1 {
		t.Errorf("numStartups = %v, want >=1", data["numStartups"])
	}
	proj := data["projects"].(map[string]any)["/work/proj"].(map[string]any)
	if proj["hasTrustDialogAccepted"] != true {
		t.Errorf("hasTrustDialogAccepted = %v", proj["hasTrustDialogAccepted"])
	}
}

func TestSeedLauncherConfigMergesExisting(t *testing.T) {
	home := t.TempDir()
	if err := os.WriteFile(filepath.Join(home, ".claude.json"),
		[]byte(`{"installMethod":"native","machineID":"abc","numStartups":0}`), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("SeedLauncherConfig: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	if data["installMethod"] != "native" {
		t.Errorf("installMethod not preserved: %v", data["installMethod"])
	}
	if data["machineID"] != "abc" {
		t.Errorf("machineID not preserved: %v", data["machineID"])
	}
	if n, _ := data["numStartups"].(float64); n < 1 {
		t.Errorf("numStartups = %v, want bumped >=1", data["numStartups"])
	}
	if data["hasCompletedOnboarding"] != true {
		t.Errorf("hasCompletedOnboarding = %v", data["hasCompletedOnboarding"])
	}
}

// workerMCPEntry extracts the worker's mcpServers entry from a decoded ~/.claude.json, failing
// the test if it (or its enclosing maps) is missing.
func workerMCPEntry(t *testing.T, data map[string]any) map[string]any {
	t.Helper()
	servers, ok := data["mcpServers"].(map[string]any)
	if !ok {
		t.Fatalf("mcpServers map missing: %v", data["mcpServers"])
	}
	entry, ok := servers["kubecoder-worker"].(map[string]any)
	if !ok {
		t.Fatalf("worker mcpServers entry missing: %v", servers)
	}
	return entry
}

// TS-07-01: the localhost MCP entry is added (type http, url = the worker localhost MCP URL,
// headers carrying ${KUBECODER_SESSION_NAME:-}); an operator mcpServers entry and every other
// key are preserved.
func TestSeedLauncherConfigMergesMCPServer(t *testing.T) {
	home := t.TempDir()
	seed := `{
	  "mcpServers": {"operator-server": {"type": "stdio", "command": "foo"}},
	  "customKey": "keep-me"
	}`
	if err := os.WriteFile(filepath.Join(home, ".claude.json"), []byte(seed), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("SeedLauncherConfig: %v", err)
	}

	data := readJSON(t, filepath.Join(home, ".claude.json"))

	// Operator entry + unrelated key preserved.
	servers := data["mcpServers"].(map[string]any)
	if _, ok := servers["operator-server"]; !ok {
		t.Errorf("operator mcpServers entry not preserved: %v", servers)
	}
	if data["customKey"] != "keep-me" {
		t.Errorf("customKey not preserved: %v", data["customKey"])
	}

	entry := workerMCPEntry(t, data)
	if entry["type"] != "http" {
		t.Errorf("type = %v, want http", entry["type"])
	}
	if entry["url"] != mcp.MCPURL {
		t.Errorf("url = %v, want %q", entry["url"], mcp.MCPURL)
	}
	headers, ok := entry["headers"].(map[string]any)
	if !ok {
		t.Fatalf("headers missing: %v", entry["headers"])
	}
	want := "${" + session.EnvVarSessionName + ":-}"
	if headers[mcp.HeaderSessionName] != want {
		t.Errorf("header %q = %v, want %q", mcp.HeaderSessionName, headers[mcp.HeaderSessionName], want)
	}
}

// TS-07-02: a second run is byte-identical (idempotent merge on the shared home).
func TestSeedLauncherConfigMCPIdempotent(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("first SeedLauncherConfig: %v", err)
	}
	first, err := os.ReadFile(filepath.Join(home, ".claude.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("second SeedLauncherConfig: %v", err)
	}
	second, err := os.ReadFile(filepath.Join(home, ".claude.json"))
	if err != nil {
		t.Fatal(err)
	}
	if string(first) != string(second) {
		t.Errorf("merge not idempotent:\n--- first ---\n%s\n--- second ---\n%s", first, second)
	}
}

// TS-07-03: when ~/.claude.json does not exist, it is created with the MCP entry plus the
// existing launcher flags, and is valid JSON.
func TestSeedLauncherConfigMCPCreatedWhenAbsent(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("SeedLauncherConfig: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	if data["hasCompletedOnboarding"] != true {
		t.Errorf("launcher flag missing: hasCompletedOnboarding = %v", data["hasCompletedOnboarding"])
	}
	entry := workerMCPEntry(t, data)
	if entry["url"] != mcp.MCPURL {
		t.Errorf("url = %v, want %q", entry["url"], mcp.MCPURL)
	}
}

// TS-07-04: the registered header KEY equals the shared mcp.HeaderSessionName constant the clear
// handler reads — the M-2 cross-file equality guard. A rename of the constant updates both sites
// atomically and can never silently make clear always-error.
func TestSeedLauncherConfigMCPHeaderKeyIsSharedConstant(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedLauncherConfig(cfg); err != nil {
		t.Fatalf("SeedLauncherConfig: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	headers := workerMCPEntry(t, data)["headers"].(map[string]any)
	if _, ok := headers[mcp.HeaderSessionName]; !ok {
		t.Errorf("registered headers %v missing the shared constant key %q", headers, mcp.HeaderSessionName)
	}
}

func TestHookScriptByteEquivalent(t *testing.T) { // TS-08-01
	want, err := os.ReadFile(filepath.Join("testdata", "record_session.sh.golden"))
	if err != nil {
		t.Fatalf("read hook golden: %v", err)
	}
	got := hookScript(session.ReportURL)
	if got != string(want) {
		t.Errorf("hook script not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", got, string(want))
	}
	// The report is keyed by the worker-injected session name.
	if !strings.Contains(got, session.EnvVarSessionName) {
		t.Errorf("hook script must key the report by %s", session.EnvVarSessionName)
	}
}

// TS-08-01: the hook reads SessionStart JSON from stdin and curl-POSTs a report to the fixed
// localhost report URL (no marker file / no jq-mv to a markerDir).
func TestHookScriptPostsReportToLocalhostURL(t *testing.T) {
	got := hookScript(session.ReportURL)
	if !strings.Contains(got, `input="$(cat)"`) {
		t.Errorf("hook must read SessionStart JSON from stdin: %q", got)
	}
	if !strings.Contains(got, "curl -fsS -X POST") {
		t.Errorf("hook must curl-POST the report: %q", got)
	}
	if !strings.Contains(got, session.ReportURL) {
		t.Errorf("hook must POST to the report URL %q: %q", session.ReportURL, got)
	}
	// No marker machinery survives (no jq-mv to a marker dir / no .json record file).
	for _, banned := range []string{"MARKER_DIR", ".json", "mv "} {
		if strings.Contains(got, banned) {
			t.Errorf("hook must not retain marker machinery (%q): %q", banned, got)
		}
	}
}

// TS-08-02: the hook bounds its retry (a few attempts + a short sleep, ~5s total) around the POST
// and continues without exiting non-zero on exhaustion (it must not block SessionStart).
func TestHookScriptBoundedRetryNeverBlocks(t *testing.T) {
	got := hookScript(session.ReportURL)
	for _, want := range []string{`while [ "$i" -lt 5 ]`, "sleep 1", "exit 0"} {
		if !strings.Contains(got, want) {
			t.Errorf("hook missing the bounded-retry form %q: %q", want, got)
		}
	}
	// On a successful POST the loop exits 0; on exhaustion it logs to stderr and exits 0 — never a
	// non-zero exit that would block Claude's SessionStart.
	if !strings.Contains(got, `echo "could not report session to worker" >&2`) {
		t.Errorf("hook must log to stderr on retry exhaustion: %q", got)
	}
	if strings.Contains(got, "exit 1") {
		t.Errorf("hook must never exit non-zero (it would block SessionStart): %q", got)
	}
}

// innerOf extracts BuildClaudeCommand's inner `bash -lc <inner>` command by the FIXED index (7:
// tmux=0, new-session=1, -d=2, -s=3, name=4, bash=5, -lc=6, inner=7) rather than the trailing
// element — WK-02 appends the tmux title-passthrough config after inner, so it is no longer last.
// Every test that used to read cmd[len(cmd)-1] reads innerOf(cmd) instead.
func innerOf(cmd []string) string { return cmd[7] }

func TestBuildClaudeCommandFreshVsResume(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{}) // cwd proj, work_root /work

	fresh := BuildClaudeCommand("claude", "", cfg.LaunchCwd())
	if got := fresh[:5]; got[0] != "tmux" || got[1] != "new-session" || got[2] != "-d" || got[3] != "-s" || got[4] != "claude" {
		t.Errorf("fresh prefix = %v", got)
	}
	innerFresh := innerOf(fresh)
	if !strings.Contains(innerFresh, "cd /work/proj") {
		t.Errorf("fresh inner missing cd: %q", innerFresh)
	}
	if !strings.Contains(innerFresh, "claude --dangerously-skip-permissions") {
		t.Errorf("fresh inner missing claude cmd: %q", innerFresh)
	}
	if strings.Contains(innerFresh, "--resume") {
		t.Errorf("fresh inner should not resume: %q", innerFresh)
	}

	resume := BuildClaudeCommand("claude-2", "8c1f-abc", cfg.LaunchCwd())
	if resume[4] != "claude-2" {
		t.Errorf("resume tmux name = %q, want claude-2", resume[4])
	}
	innerResume := innerOf(resume)
	if !strings.Contains(innerResume, "claude --resume 8c1f-abc --dangerously-skip-permissions") {
		t.Errorf("resume inner = %q", innerResume)
	}
}

// TS-04-01 (WK-04): BuildClaudeCommand cd's to the given cwd VERBATIM (no WorkRoot join).
func TestBuildClaudeCommandCdsToCwdVerbatim(t *testing.T) {
	cmd := BuildClaudeCommand("claude", "", "/work/DesignAssistant")
	inner := innerOf(cmd)
	if !strings.Contains(inner, "cd /work/DesignAssistant") {
		t.Errorf("inner = %q, want cd /work/DesignAssistant verbatim", inner)
	}
}

// TS-04-02 (RE-06): a non-/work cwd cd's verbatim — never /work/home/me.
func TestBuildClaudeCommandCdsToNonWorkCwd(t *testing.T) {
	cmd := BuildClaudeCommand("claude", "", "/home/me")
	inner := innerOf(cmd)
	if !strings.Contains(inner, "cd /home/me") {
		t.Errorf("inner = %q, want cd /home/me verbatim", inner)
	}
	if strings.Contains(inner, "/work/home/me") {
		t.Errorf("inner = %q, must NOT re-root the cwd to /work/home/me", inner)
	}
}

// TestBuildClaudeCommandExportsSessionName is the WK-02 regression: a non-boot session's name
// must be carried into its own tmux session by the constructed command (the inner bash -lc
// export), not just as the `-s <name>` tmux session name. The tmux server captures the boot
// session's process env as its global env and discards the launcher's per-session value for
// every later client session, so the name must reach the session through the command itself.
// This fails against the pre-fix code (which only set `-s claude-2` and never exported the name
// in the inner command).
func TestBuildClaudeCommandExportsSessionName(t *testing.T) { // WK-02
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})

	cmd := BuildClaudeCommand("claude-2", "", cfg.LaunchCwd())
	inner := innerOf(cmd)
	want := "export " + session.EnvVarSessionName + "=" + shellQuote("claude-2")
	if !strings.Contains(inner, want) {
		t.Errorf("inner command must export the per-session name (%q): %q", want, inner)
	}
}

// TS-05-01 (WK-02/#99, hotfixed): BuildClaudeCommand chains the tmux title-passthrough config onto
// the SAME invocation, as standalone ";"-separated argv tokens (not embedded in the bash -lc
// string): both `set-option -t <name> set-titles on` and `set-option -t <name> set-titles-string #T`,
// so the attached terminal shows Claude's own (pane/OSC) title, not tmux's default session:window
// label. The "-t" target is the PLAIN exact session name, never session.TmuxTarget's "=<name>"
// exact-match token — real tmux's `set-option -t` rejects the "=" prefix and fails the whole chained
// invocation (live-verified against tmux 3.5a), so a regression back to the "=<name>" form would
// break every session launch in prod even though this assertion runs only against a fake runner.
func TestBuildClaudeCommandEmitsTitlePassthrough(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	cmd := BuildClaudeCommand("claude-2", "", cfg.LaunchCwd())

	want := []string{
		"tmux", "new-session", "-d", "-s", "claude-2", "bash", "-lc", innerOf(cmd),
		";", "set-option", "-t", "claude-2", "set-titles", "on",
		";", "set-option", "-t", "claude-2", "set-titles-string", "#T",
	}
	if len(cmd) != len(want) {
		t.Fatalf("cmd len = %d, want %d\ncmd  = %v\nwant = %v", len(cmd), len(want), cmd, want)
	}
	for i := range want {
		if cmd[i] != want[i] {
			t.Errorf("cmd[%d] = %q, want %q\ncmd  = %v\nwant = %v", i, cmd[i], want[i], cmd, want)
		}
	}
	// The tmux title-passthrough options are never embedded in the bash -lc string — they must
	// reach tmux as their own argv commands after the bare ";" separator.
	if strings.Contains(innerOf(cmd), "set-titles") {
		t.Errorf("inner bash -lc command must NOT carry the tmux title config: %q", innerOf(cmd))
	}
	// Regression guard: the "-t" targets must be the plain exact session name, never tmux's "="
	// exact-match token — real tmux's set-option rejects "=<name>" and fails the whole chained
	// invocation (the live-verified prod regression this brief fixes).
	for i, tok := range cmd {
		if tok == "-t" && i+1 < len(cmd) && strings.HasPrefix(cmd[i+1], "=") {
			t.Errorf("cmd[%d] targets %q via tmux's \"=\" exact-match form, which real set-option rejects: %v", i+1, cmd[i+1], cmd)
		}
	}
}

// --- launch lifecycle with fake seams ---

type captureRunner struct{ calls []wexec.Spec }

func (c *captureRunner) Run(spec wexec.Spec) (string, error) {
	c.calls = append(c.calls, spec)
	return "", nil
}

// launcherWith builds a Launcher with scripted seams: the session is not already alive and the
// survival-poll decision is replaced wholesale with the scripted boolean sequence.
func launcherWith(cfg *config.Config, run wexec.Runner, survived []bool) *Launcher {
	idx := 0
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false } // not already running
	l.surviveOverride = func() bool {
		v := survived[idx]
		idx++
		return v
	}
	return l
}

func TestLaunchSessionInjectsName(t *testing.T) { // FM-05 env injection
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: "/tmp/home-xyz"})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if err := l.LaunchSession("claude-2", "", cfg.LaunchCwd()); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	spec := run.calls[0]
	if spec.Args[4] != "claude-2" {
		t.Errorf("tmux session name = %q, want claude-2", spec.Args[4])
	}
	// The per-session name reaches the new tmux session through the constructed command
	// itself (the inner bash -lc export), not the launcher's process env — the latter is
	// discarded by the tmux server for non-boot sessions (the live LV-01 bug).
	inner := innerOf(spec.Args)
	if !strings.Contains(inner, "export "+session.EnvVarSessionName+"=claude-2") {
		t.Errorf("launch command missing per-session export %s=claude-2: %q", session.EnvVarSessionName, inner)
	}
	if !hasEnv(spec.Env, "HOME=/tmp/home-xyz") {
		t.Errorf("launch env missing HOME override: %v", spec.Env)
	}
}

// TS-04-03 (V21): LaunchSession seeds the per-project trust flags for the CHOSEN launch cwd in
// ~/.claude.json (so a session in a non-default cwd never stalls at the folder-trust dialog).
func TestLaunchSessionSeedsChosenCwdTrust(t *testing.T) {
	home := t.TempDir()
	chosen := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if err := l.LaunchSession("claude", "", chosen); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	projects, ok := data["projects"].(map[string]any)
	if !ok {
		t.Fatalf("projects map missing: %v", data["projects"])
	}
	proj, ok := projects[chosen].(map[string]any)
	if !ok {
		t.Fatalf("chosen-cwd project entry missing: %v", projects)
	}
	if proj["hasTrustDialogAccepted"] != true {
		t.Errorf("hasTrustDialogAccepted = %v, want true (V21)", proj["hasTrustDialogAccepted"])
	}
	if proj["hasCompletedProjectOnboarding"] != true {
		t.Errorf("hasCompletedProjectOnboarding = %v, want true (V21)", proj["hasCompletedProjectOnboarding"])
	}
}

// SeedProjectTrust merges the trust flags for a chosen cwd and preserves every other key
// (idempotent, mirrors SeedLauncherConfig).
func TestSeedProjectTrustMergesAndPreserves(t *testing.T) {
	home := t.TempDir()
	if err := os.WriteFile(filepath.Join(home, ".claude.json"),
		[]byte(`{"customKey":"keep-me","projects":{"/work/proj":{"hasTrustDialogAccepted":true}}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := SeedProjectTrust(cfg, "/home/me"); err != nil {
		t.Fatalf("SeedProjectTrust: %v", err)
	}
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	if data["customKey"] != "keep-me" {
		t.Errorf("customKey not preserved: %v", data["customKey"])
	}
	projects := data["projects"].(map[string]any)
	if _, ok := projects["/work/proj"].(map[string]any); !ok {
		t.Errorf("existing project entry not preserved: %v", projects)
	}
	proj, ok := projects["/home/me"].(map[string]any)
	if !ok {
		t.Fatalf("chosen-cwd project entry missing: %v", projects)
	}
	if proj["hasTrustDialogAccepted"] != true || proj["hasCompletedProjectOnboarding"] != true {
		t.Errorf("trust flags not set for the chosen cwd: %v", proj)
	}
}

func TestLaunchSessionResumeSurvives(t *testing.T) { // TS-03-01
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd()); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	if !strings.Contains(strings.Join(run.calls[0].Args, " "), "--resume sess-1") {
		t.Errorf("first call should resume: %v", run.calls[0].Args)
	}
}

func TestLaunchSessionResumeFallsBackToFresh(t *testing.T) { // TS-03-02
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{false, true})
	if err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd()); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 2 {
		t.Fatalf("calls = %d, want 2", len(run.calls))
	}
	if !strings.Contains(strings.Join(run.calls[0].Args, " "), "--resume sess-1") {
		t.Errorf("first call should resume: %v", run.calls[0].Args)
	}
	if strings.Contains(strings.Join(run.calls[1].Args, " "), "--resume") {
		t.Errorf("second call should be fresh: %v", run.calls[1].Args)
	}
	// Fresh-fallback keeps the SAME name (the slot).
	if run.calls[1].Args[4] != "claude" {
		t.Errorf("fresh-fallback name = %q, want claude (slot kept)", run.calls[1].Args[4])
	}
}

func TestLaunchSessionFreshFailureRaises(t *testing.T) { // TS-03-06
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{false})
	err := l.LaunchSession("claude", "", cfg.LaunchCwd())
	if err == nil || !strings.Contains(err.Error(), "did not survive") {
		t.Fatalf("err = %v, want 'did not survive'", err)
	}
	if len(run.calls) != 1 {
		t.Errorf("calls = %d, want 1 (no pointless second attempt)", len(run.calls))
	}
}

func TestLaunchSessionResumeAndFreshFailureRaises(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{false, false})
	err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd())
	if err == nil || !strings.Contains(err.Error(), "did not survive") {
		t.Fatalf("err = %v, want 'did not survive'", err)
	}
	if len(run.calls) != 2 {
		t.Errorf("calls = %d, want 2", len(run.calls))
	}
}

func TestLaunchSessionSkipsWhenAlreadyRunning(t *testing.T) { // TS-03-03
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return true }
	if err := l.LaunchSession("claude", "", cfg.LaunchCwd()); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 0 {
		t.Errorf("calls = %d, want 0 (left running session alone)", len(run.calls))
	}
}

// fakeClock advances monotonic on sleep instead of waiting.
type fakeClock struct{ now float64 }

func (c *fakeClock) monotonic() float64    { return c.now }
func (c *fakeClock) sleep(seconds float64) { c.now += seconds }

func TestSessionSurvivedDetectsEarlyDeath(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	l := NewLauncher(cfg, &captureRunner{})
	l.newClock = func() clock { return &fakeClock{} }
	seq := []bool{true, true, false} // alive at first, then the resume collapses
	idx := 0
	l.tmuxAlive = func(string) bool {
		v := seq[idx]
		idx++
		return v
	}
	if l.sessionSurvived("claude", 1.0, 0.25) {
		t.Errorf("expected early death to be detected (false)")
	}
}

func TestSessionSurvivedTrueWhenStaysUp(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	l := NewLauncher(cfg, &captureRunner{})
	l.newClock = func() clock { return &fakeClock{} }
	l.tmuxAlive = func(string) bool { return true }
	if !l.sessionSurvived("claude", 0.5, 0.25) {
		t.Errorf("expected survived true when always alive")
	}
}

func hasEnv(env []string, want string) bool {
	for _, kv := range env {
		if kv == want {
			return true
		}
	}
	return false
}

func readJSON(t *testing.T, path string) map[string]any {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := json.Unmarshal(data, &m); err != nil {
		t.Fatalf("decode %s: %v", path, err)
	}
	return m
}
