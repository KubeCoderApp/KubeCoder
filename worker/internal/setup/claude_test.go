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

func TestHookScriptByteEquivalent(t *testing.T) { // TS-07-04
	want, err := os.ReadFile(filepath.Join("testdata", "record_session.sh.golden"))
	if err != nil {
		t.Fatalf("read hook golden: %v", err)
	}
	got := hookScript("/work/.kubecoder/sessions")
	if got != string(want) {
		t.Errorf("hook script not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", got, string(want))
	}
	// The marker is keyed by the worker-injected session name.
	if !strings.Contains(got, session.EnvVarSessionName) {
		t.Errorf("hook script must key the marker by %s", session.EnvVarSessionName)
	}
}

func TestBuildClaudeCommandFreshVsResume(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{}) // cwd proj, work_root /work

	fresh := BuildClaudeCommand(cfg, "claude", "")
	if got := fresh[:5]; got[0] != "tmux" || got[1] != "new-session" || got[2] != "-d" || got[3] != "-s" || got[4] != "claude" {
		t.Errorf("fresh prefix = %v", got)
	}
	innerFresh := fresh[len(fresh)-1]
	if !strings.Contains(innerFresh, "cd /work/proj") {
		t.Errorf("fresh inner missing cd: %q", innerFresh)
	}
	if !strings.Contains(innerFresh, "claude --dangerously-skip-permissions") {
		t.Errorf("fresh inner missing claude cmd: %q", innerFresh)
	}
	if strings.Contains(innerFresh, "--resume") {
		t.Errorf("fresh inner should not resume: %q", innerFresh)
	}

	resume := BuildClaudeCommand(cfg, "claude-2", "8c1f-abc")
	if resume[4] != "claude-2" {
		t.Errorf("resume tmux name = %q, want claude-2", resume[4])
	}
	innerResume := resume[len(resume)-1]
	if !strings.Contains(innerResume, "claude --resume 8c1f-abc --dangerously-skip-permissions") {
		t.Errorf("resume inner = %q", innerResume)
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

	cmd := BuildClaudeCommand(cfg, "claude-2", "")
	inner := cmd[len(cmd)-1]
	want := "export " + session.EnvVarSessionName + "=" + shellQuote("claude-2")
	if !strings.Contains(inner, want) {
		t.Errorf("inner command must export the per-session name (%q): %q", want, inner)
	}
}

// --- launch lifecycle with fake seams ---

type captureRunner struct{ calls []wexec.Spec }

func (c *captureRunner) Run(spec wexec.Spec) error {
	c.calls = append(c.calls, spec)
	return nil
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
	if err := l.LaunchSession("claude-2", ""); err != nil {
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
	inner := spec.Args[len(spec.Args)-1]
	if !strings.Contains(inner, "export "+session.EnvVarSessionName+"=claude-2") {
		t.Errorf("launch command missing per-session export %s=claude-2: %q", session.EnvVarSessionName, inner)
	}
	if !hasEnv(spec.Env, "HOME=/tmp/home-xyz") {
		t.Errorf("launch env missing HOME override: %v", spec.Env)
	}
}

func TestLaunchSessionResumeSurvives(t *testing.T) { // TS-03-01
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := launcherWith(cfg, run, []bool{true})
	if err := l.LaunchSession("claude", "sess-1"); err != nil {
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
	if err := l.LaunchSession("claude", "sess-1"); err != nil {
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
	err := l.LaunchSession("claude", "")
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
	err := l.LaunchSession("claude", "sess-1")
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
	if err := l.LaunchSession("claude", ""); err != nil {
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
