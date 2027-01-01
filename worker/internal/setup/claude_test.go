package setup

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/mcp"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// recordRenderOutcome leaves in dir the outcome a render that ended with renderErr records, so a test
// of the daemon's step runs against the hand-off without running the render.
func recordRenderOutcome(t *testing.T, dir string, renderErr error) {
	t.Helper()
	if err := writePolicyOutcome(dir, renderErr); err != nil {
		t.Fatalf("record the render outcome: %v", err)
	}
}

// renderEnviron is the environment an init container hands the render mode for cfg: env.json at a
// path of its own, and nothing of the daemon's — no HOME, no token.
func renderEnviron(t *testing.T, cfg *config.Config) map[string]string {
	t.Helper()
	raw, err := json.Marshal(cfg.Env)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "env.json")
	if err := os.WriteFile(path, raw, 0o644); err != nil {
		t.Fatal(err)
	}
	return map[string]string{"KUBECODER_ENV_JSON": path}
}

// TS-01: the render writes the per-env CLAUDE.md into the managed dir (D137) with both hook scripts
// (0755) and the managed settings that register them beside it — creating a managed dir that does
// not exist yet — and writes nothing at all into the shared home.
func TestRenderPolicyWritesPreambleHookScriptsAndManagedSettings(t *testing.T) {
	home := t.TempDir()
	managedDir := filepath.Join(t.TempDir(), "etc", "claude-code")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, ManagedClaudeMdDir: managedDir})
	if err := RenderPolicy(cfg); err != nil {
		t.Fatalf("RenderPolicy: %v", err)
	}

	md, err := os.ReadFile(filepath.Join(managedDir, "CLAUDE.md"))
	if err != nil {
		t.Fatalf("CLAUDE.md not at managed dir: %v", err)
	}
	if !strings.Contains(string(md), cfg.Env.EnvId) {
		t.Errorf("CLAUDE.md missing env id")
	}
	if left := managedDirEntries(t, home); len(left) != 0 {
		t.Errorf("the render wrote into the shared home: %v", left)
	}

	hookPath := filepath.Join(managedDir, "record_session.sh")
	info, err := os.Stat(hookPath)
	if err != nil {
		t.Fatalf("hook script missing: %v", err)
	}
	if info.Mode().Perm() != 0o755 {
		t.Errorf("hook script mode = %v, want 0755", info.Mode().Perm())
	}
	script, err := os.ReadFile(hookPath)
	if err != nil {
		t.Fatal(err)
	}
	if string(script) != hookScript(session.ReportURL) {
		t.Errorf("hook script is not the SessionStart reporter:\n%s", script)
	}

	managedSettings := filepath.Join(managedDir, "managed-settings.json")
	managedInfo, err := os.Stat(managedSettings)
	if err != nil {
		t.Fatalf("managed settings missing: %v", err)
	}
	if managedInfo.Mode().Perm() != 0o644 {
		t.Errorf("managed settings mode = %v, want 0644", managedInfo.Mode().Perm())
	}
	managed := readJSON(t, managedSettings)
	entry := managed["hooks"].(map[string]any)["SessionStart"].([]any)[0].(map[string]any)["hooks"].([]any)[0].(map[string]any)
	if entry["type"] != "command" {
		t.Errorf("hook type = %v, want command", entry["type"])
	}
	if entry["command"] != hookPath {
		t.Errorf("hook command = %v, want %q", entry["command"], hookPath)
	}
}

// The daemon's step keeps its two home-side writes — the launcher-config seed and the
// skipDangerousModePermissionPrompt flag, with no hook claimed in shared-home settings — and writes
// nothing where the render writes: the managed dir holds what the render left, byte for byte, and
// no ~/.claude/kubecoder/ is created.
func TestInstallClaudeWritesTheHomeSideAndNothingOfThePolicy(t *testing.T) {
	home := t.TempDir()
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, ManagedClaudeMdDir: managedDir})
	RunPolicyRender(managedDir, renderEnviron(t, cfg), io.Discard)
	before := dirContents(t, managedDir)

	if err := InstallClaude(cfg); err != nil {
		t.Fatalf("InstallClaude: %v", err)
	}

	settings := readJSON(t, filepath.Join(home, ".claude", "settings.json"))
	if _, ok := settings["hooks"]; ok {
		t.Errorf("shared-home settings.json must claim no hook: %v", settings["hooks"])
	}
	if settings["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("skipDangerousModePermissionPrompt = %v, want true", settings["skipDangerousModePermissionPrompt"])
	}
	if readJSON(t, filepath.Join(home, ".claude.json"))["hasCompletedOnboarding"] != true {
		t.Errorf("the launcher config was not seeded")
	}

	if _, err := os.Stat(filepath.Join(home, ".claude", "kubecoder")); !os.IsNotExist(err) {
		t.Errorf("the step created ~/.claude/kubecoder; os.Stat err = %v", err)
	}
	after := dirContents(t, managedDir)
	if len(after) != len(before) {
		t.Fatalf("the step changed the managed dir's file set: %v, was %v", after, before)
	}
	for name, content := range before {
		if after[name] != content {
			t.Errorf("the step rewrote %s in the managed dir", name)
		}
	}
}

// dirContents maps each file in dir to its content.
func dirContents(t *testing.T, dir string) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, name := range managedDirEntries(t, dir) {
		raw, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			t.Fatal(err)
		}
		out[name] = string(raw)
	}
	return out
}

// The hand-off, success: the mode renders from env.json alone and records an outcome the step reads
// as done.
func TestPolicyRenderRecordsSuccessForTheStep(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	var out strings.Builder
	RunPolicyRender(managedDir, renderEnviron(t, cfg), &out)

	if !strings.Contains(out.String(), "rendered the managed policy into "+managedDir) {
		t.Errorf("the mode did not say what it rendered: %q", out.String())
	}
	outcome := readJSON(t, filepath.Join(managedDir, policyOutcomeFile))
	if outcome["rendered"] != true {
		t.Errorf("outcome = %v, want rendered", outcome)
	}
	if _, ok := outcome["error"]; ok {
		t.Errorf("a successful render recorded an error: %v", outcome)
	}
	want := []string{"CLAUDE.md", managedSettingsFile, "record_session.sh", policyOutcomeFile, "signal_activity.sh"}
	if got := managedDirEntries(t, managedDir); strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("managed dir = %v, want %v", got, want)
	}
	if err := InstallClaude(cfg); err != nil {
		t.Errorf("the step failed on a successful render: %v", err)
	}
}

// The hand-off, failure: a render that fails — here on an env.json that is not there — returns
// normally, records its error, and the step fails with exactly that error. The step has still made
// its home-side write.
func TestPolicyRenderRecordsFailureAndTheStepReportsIt(t *testing.T) {
	home := t.TempDir()
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, ManagedClaudeMdDir: managedDir})
	missing := filepath.Join(t.TempDir(), "env.json")
	var out strings.Builder
	RunPolicyRender(managedDir, map[string]string{"KUBECODER_ENV_JSON": missing}, &out)

	_, loadErr := config.Load(map[string]string{"KUBECODER_ENV_JSON": missing})
	if loadErr == nil {
		t.Fatal("the fixture's env.json loads; the render cannot fail on it")
	}
	if !strings.Contains(out.String(), "managed policy render failed: "+loadErr.Error()) {
		t.Errorf("the mode did not say why it failed: %q", out.String())
	}
	outcome := readJSON(t, filepath.Join(managedDir, policyOutcomeFile))
	if outcome["rendered"] != false || outcome["error"] != loadErr.Error() {
		t.Errorf("outcome = %v, want the load error %q", outcome, loadErr)
	}

	err := InstallClaude(cfg)
	if err == nil || err.Error() != loadErr.Error() {
		t.Errorf("step error = %v, want the render's own %q", err, loadErr)
	}
	if readJSON(t, filepath.Join(home, ".claude", "settings.json"))["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("the step did not write the settings flag before reporting the failed render")
	}
}

// With no outcome to read — no render ran, or it could record nothing — the step fails and says so.
func TestInstallClaudeFailsWhenTheRenderLeftNoOutcome(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	err := InstallClaude(cfg)
	if err == nil {
		t.Fatal("the step passed with no render outcome")
	}
	if !strings.Contains(err.Error(), "left no outcome") || !strings.Contains(err.Error(), policyOutcomeFile) {
		t.Errorf("step error = %q, want it to name the missing outcome", err)
	}
}

// An outcome that does not decode is no outcome: the step fails rather than reading it as success.
func TestInstallClaudeFailsOnAnUnreadableOutcome(t *testing.T) {
	managedDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(managedDir, policyOutcomeFile), []byte("}{"), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	if err := InstallClaude(cfg); err == nil || !strings.Contains(err.Error(), policyOutcomeFile) {
		t.Errorf("step error = %v, want a decode failure naming the outcome", err)
	}
}

// An init container runs again when the pod's sandbox is recreated, over what the emptyDir kept. The
// second render succeeds over the first's files — a hook script that lost its mode included — and
// leaves the same content.
func TestPolicyRenderRunsAgainOverItsOwnOutput(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	environ := renderEnviron(t, cfg)
	RunPolicyRender(managedDir, environ, io.Discard)
	first := dirContents(t, managedDir)
	hookPath := filepath.Join(managedDir, "record_session.sh")
	if err := os.Chmod(hookPath, 0o644); err != nil {
		t.Fatal(err)
	}

	RunPolicyRender(managedDir, environ, io.Discard)

	if err := InstallClaude(cfg); err != nil {
		t.Fatalf("the step failed after a second render: %v", err)
	}
	second := dirContents(t, managedDir)
	if len(second) != len(first) {
		t.Fatalf("second render left %v, first left %v", second, first)
	}
	for name, content := range first {
		if second[name] != content {
			t.Errorf("%s differs after the second render", name)
		}
	}
	info, err := os.Stat(hookPath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o755 {
		t.Errorf("hook script mode after the second render = %v, want 0755", info.Mode().Perm())
	}
}

// A run that fails over an earlier success replaces that success: the step reads the failure, never
// the outcome the emptyDir kept from the run before.
func TestPolicyRenderFailureReplacesAnEarlierSuccess(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	RunPolicyRender(managedDir, renderEnviron(t, cfg), io.Discard)
	if err := InstallClaude(cfg); err != nil {
		t.Fatalf("the first render did not succeed: %v", err)
	}

	missing := filepath.Join(t.TempDir(), "env.json")
	RunPolicyRender(managedDir, map[string]string{"KUBECODER_ENV_JSON": missing}, io.Discard)

	if err := InstallClaude(cfg); err == nil || !strings.Contains(err.Error(), missing) {
		t.Errorf("step error = %v, want the second render's failure", err)
	}
}

// A run that can record nothing leaves no outcome standing, an earlier run's included. The policy
// dir here is a regular file, so neither the render nor the outcome can be written; the mode still
// returns, and says both.
func TestPolicyRenderThatCannotRecordReturnsAndLeavesNoOutcome(t *testing.T) {
	blocked := filepath.Join(t.TempDir(), "claude-code")
	if err := os.WriteFile(blocked, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: blocked})
	var out strings.Builder
	RunPolicyRender(blocked, renderEnviron(t, cfg), &out)

	for _, want := range []string{"managed policy render failed: ", "could not record the render outcome: "} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("the mode's output lacks %q: %q", want, out.String())
		}
	}
	if err := InstallClaude(cfg); err == nil || !strings.Contains(err.Error(), "left no outcome") {
		t.Errorf("step error = %v, want the missing outcome", err)
	}
}

// The removal of an earlier outcome is what keeps it from standing in for a run that recorded
// nothing: the render itself, before any outcome is written for it, has already dropped the one the
// run before left.
func TestPolicyRenderDropsTheEarlierOutcomeBeforeItRenders(t *testing.T) {
	managedDir := t.TempDir()
	recordRenderOutcome(t, managedDir, nil)
	missing := filepath.Join(t.TempDir(), "env.json")
	if err := renderPolicyInto(managedDir, map[string]string{"KUBECODER_ENV_JSON": missing}); err == nil {
		t.Fatal("the render passed on a missing env.json")
	}
	if _, err := os.Stat(filepath.Join(managedDir, policyOutcomeFile)); !os.IsNotExist(err) {
		t.Errorf("the earlier outcome survived the next run's start; os.Stat err = %v", err)
	}
}

// The seam between the wire model and the renderer: the entries the controller projected in
// WorkerEnvConfig.Kubeconfigs are what the rendered CLAUDE.md lists — file and description alike, in
// projection order. Every other render test builds a claudemd.Context by hand and so runs on the far
// side of this mapping.
func TestRenderCarriesProjectedKubeconfigsIntoClaudeMd(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	cfg.Env.Kubeconfigs = []contracts.WorkerKubeconfig{
		{File: "config", Description: "the alpha cluster, read-only."},
		{File: "config-beta-write", Description: "write access on the beta cluster."},
	}
	if err := RenderPolicy(cfg); err != nil {
		t.Fatalf("RenderPolicy: %v", err)
	}

	md, err := os.ReadFile(filepath.Join(managedDir, "CLAUDE.md"))
	if err != nil {
		t.Fatalf("CLAUDE.md not at managed dir: %v", err)
	}
	first := strings.Index(string(md), "- `~/.kube/config` — the alpha cluster, read-only.")
	second := strings.Index(string(md), "- `~/.kube/config-beta-write` — write access on the beta cluster.")
	if first < 0 || second < 0 {
		t.Fatalf("projected entries not rendered (first=%d second=%d):\n%s", first, second, md)
	}
	if second < first {
		t.Errorf("entries rendered out of projection order: first=%d second=%d", first, second)
	}
}

// testManualURL stands in for the address the controller stamps on the pod (manual.EnvVar). It is
// deliberately not the homelab's own address: a template that hard-coded one would still pass a
// render asserted against it.
const testManualURL = "https://kubecoder.example/help/"

// The seam between the address the controller stamps on the pod and the pointer the preamble
// carries: claudeMdContext reads KUBECODER_MANUAL_URL from the process environment (no Config field
// passes it through Load), so every claudemd render test builds its Context on the far side of this
// read. Both branches, because the absence is a behaviour too — a pod composed by a deployment that
// stamps no address gets no pointer at all rather than one without a target.
func TestRenderCarriesStampedManualURLIntoClaudeMd(t *testing.T) {
	t.Setenv(manual.EnvVar, testManualURL)
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	if err := RenderPolicy(cfg); err != nil {
		t.Fatalf("RenderPolicy: %v", err)
	}
	md, err := os.ReadFile(filepath.Join(managedDir, "CLAUDE.md"))
	if err != nil {
		t.Fatalf("CLAUDE.md not at managed dir: %v", err)
	}
	if !strings.Contains(string(md), "read the operator manual at "+testManualURL) {
		t.Errorf("the stamped manual address did not reach the rendered preamble:\n%s", md)
	}

	unsetEnv(t, manual.EnvVar)
	unstampedDir := t.TempDir()
	unstamped := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: unstampedDir})
	if err := RenderPolicy(unstamped); err != nil {
		t.Fatalf("RenderPolicy (unstamped): %v", err)
	}
	md, err = os.ReadFile(filepath.Join(unstampedDir, "CLAUDE.md"))
	if err != nil {
		t.Fatalf("CLAUDE.md not at managed dir: %v", err)
	}
	if strings.Contains(string(md), "operator manual") {
		t.Errorf("a pod carrying no manual address rendered a pointer anyway:\n%s", md)
	}
}

func TestInstallClaudeMergesExistingSettings(t *testing.T) {
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), []byte(`{"theme":"dark"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, ManagedClaudeMdDir: t.TempDir()})
	recordRenderOutcome(t, cfg.ManagedClaudeMdDir, nil)
	if err := InstallClaude(cfg); err != nil {
		t.Fatalf("InstallClaude: %v", err)
	}

	merged := readJSON(t, filepath.Join(claudeDir, "settings.json"))
	if merged["theme"] != "dark" {
		t.Errorf("theme not preserved: %v", merged["theme"])
	}
	if merged["skipDangerousModePermissionPrompt"] != true {
		t.Errorf("flag not merged in: %v", merged)
	}
	if _, ok := merged["hooks"]; ok {
		t.Errorf("no hook may be added to shared-home settings: %v", merged["hooks"])
	}
}

// A shared home carrying the hook registrations an OLDER worker wrote into settings.json — on the
// scripts it kept under ~/.claude/kubecoder/ — comes out of the step with the worker's own entries
// gone — they would double-fire beside the managed copy — while every entry the worker did not write
// survives, including an operator's own on one of the same three events. This is the fleet-shared
// home's upgrade path: it outlives the pod and every environment has one.
func TestInstallClaudePrunesTheWorkerOwnHooksFromSharedHomeSettings(t *testing.T) {
	home := t.TempDir()
	claudeDir := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeDir, 0o755); err != nil {
		t.Fatal(err)
	}
	hookPath := filepath.Join(claudeDir, "kubecoder", "record_session.sh")
	activityPath := filepath.Join(claudeDir, "kubecoder", "signal_activity.sh")
	operatorHook := map[string]any{
		"hooks": []any{map[string]any{"type": "command", "command": "/opt/mine/on_stop.sh"}},
	}
	seed := map[string]any{"hooks": map[string]any{
		"SessionStart":     hookRegistration(hookPath),
		"UserPromptSubmit": hookRegistration(activityPath),
		// The operator's own Stop hook sits beside the worker's, on the event the worker used to
		// overwrite outright.
		"Stop":       []any{hookRegistration(activityPath)[0], operatorHook},
		"PreToolUse": []any{operatorHook},
	}}
	b, err := json.Marshal(seed)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeDir, "settings.json"), b, 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, ManagedClaudeMdDir: t.TempDir()})
	recordRenderOutcome(t, cfg.ManagedClaudeMdDir, nil)
	if err := InstallClaude(cfg); err != nil {
		t.Fatalf("InstallClaude: %v", err)
	}

	hooks, ok := readJSON(t, filepath.Join(claudeDir, "settings.json"))["hooks"].(map[string]any)
	if !ok {
		t.Fatalf("the operator's own hooks were dropped with the worker's")
	}
	for _, event := range []string{"SessionStart", "UserPromptSubmit"} {
		if _, ok := hooks[event]; ok {
			t.Errorf("worker-only event %q survived in shared home: %v", event, hooks[event])
		}
	}
	for _, event := range []string{"Stop", "PreToolUse"} {
		groups, ok := hooks[event].([]any)
		if !ok || len(groups) != 1 {
			t.Fatalf("%s = %v, want the operator's single group", event, hooks[event])
		}
		cmd := groups[0].(map[string]any)["hooks"].([]any)[0].(map[string]any)["command"]
		if cmd != "/opt/mine/on_stop.sh" {
			t.Errorf("%s command = %v, want the operator's script", event, cmd)
		}
	}
}

func TestSeedLauncherConfigWritesUnattendedFlags(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home}) // cwd "proj" -> /work/proj
	SeedLauncherConfig(cfg)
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
	SeedLauncherConfig(cfg)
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
	SeedLauncherConfig(cfg)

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
	// The key is the shared mcp.HeaderSessionName constant the handler side reads back, so a
	// rename can never leave the registration and the read on different keys.
	want := "${" + session.EnvVarSessionName + ":-}"
	if headers[mcp.HeaderSessionName] != want {
		t.Errorf("header %q = %v, want %q", mcp.HeaderSessionName, headers[mcp.HeaderSessionName], want)
	}
}

// TS-07-02: a second run is byte-identical (idempotent merge on the shared home).
func TestSeedLauncherConfigMCPIdempotent(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	SeedLauncherConfig(cfg)
	first, err := os.ReadFile(filepath.Join(home, ".claude.json"))
	if err != nil {
		t.Fatal(err)
	}
	SeedLauncherConfig(cfg)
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
	SeedLauncherConfig(cfg)
	data := readJSON(t, filepath.Join(home, ".claude.json"))
	if data["hasCompletedOnboarding"] != true {
		t.Errorf("launcher flag missing: hasCompletedOnboarding = %v", data["hasCompletedOnboarding"])
	}
	entry := workerMCPEntry(t, data)
	if entry["url"] != mcp.MCPURL {
		t.Errorf("url = %v, want %q", entry["url"], mcp.MCPURL)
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

// runHookScript runs the SessionStart hook with the SessionStart JSON on stdin.
func runHookScript(t *testing.T, reportURL, sessionName, stdin string) error {
	t.Helper()
	return runScript(t, "record_session.sh", hookScript(reportURL), sessionName, stdin)
}

// runScript writes a hook script to a temp file and runs it under /bin/sh with the hook JSON on
// stdin, returning the script's exit error (nil on 0). sessionName is exported into the child's
// environment only when non-empty, so the caller can drive the unset case.
func runScript(t *testing.T, name, script, sessionName, stdin string) error {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		t.Fatalf("write hook: %v", err)
	}
	cmd := exec.Command("/bin/sh", path)
	cmd.Stdin = strings.NewReader(stdin)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH")}
	if sessionName != "" {
		cmd.Env = append(cmd.Env, session.EnvVarSessionName+"="+sessionName)
	}
	out, err := cmd.CombinedOutput()
	if len(out) > 0 {
		t.Logf("hook output: %s", out)
	}
	return err
}

// ~/.claude is shared home, so an operator's own terminal `claude` — one the worker never launched —
// inherits the SessionStart hook with no $KUBECODER_SESSION_NAME. The hook must then be a silent
// no-op instead of dying on `set -u` (which surfaces as a SessionStart hook error).
func TestHookScriptNoOpsWithoutSessionName(t *testing.T) {
	posts := make(chan string, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		posts <- string(b)
	}))
	defer srv.Close()
	body := `{"session_id":"abc","cwd":"/work/proj","source":"startup"}`

	if err := runHookScript(t, srv.URL, "", body); err != nil {
		t.Errorf("hook must exit 0 with the session name unset: %v", err)
	}
	select {
	case got := <-posts:
		t.Errorf("hook must not report without a session name; POSTed %q", got)
	default:
	}
}

// The guard gates nothing else: with the name exported the hook still POSTs its report.
func TestHookScriptReportsWithSessionName(t *testing.T) {
	posts := make(chan string, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		posts <- string(b)
	}))
	defer srv.Close()
	body := `{"session_id":"abc","cwd":"/work/proj","source":"startup"}`

	if err := runHookScript(t, srv.URL, "claude-1", body); err != nil {
		t.Fatalf("hook with a session name: %v", err)
	}
	select {
	case got := <-posts:
		if !strings.Contains(got, `"name":"claude-1"`) {
			t.Errorf("report missing the session name: %q", got)
		}
	default:
		t.Errorf("hook did not POST a report")
	}
}

// CT-P3-01: RenderPolicy also installs the turn-boundary hook — its own executable script beside the
// reporter, in the managed dir — and the managed settings end up claiming EXACTLY three hook events:
// SessionStart on the reporter, UserPromptSubmit + Stop on the turn-boundary script. This is what
// makes a title / lastActivityAt move reach the worker within one turn boundary instead of waiting
// for a consumer to ask. The events are spelled out here rather than read off turnBoundaryHooks:
// the choice of event is what this phase decides, and a test that ranges over the production slice
// passes just as green with the per-tool events that would poke many times per turn.
func TestRenderPolicyInstallsTurnBoundaryHook(t *testing.T) {
	managedDir := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), ManagedClaudeMdDir: managedDir})
	if err := RenderPolicy(cfg); err != nil {
		t.Fatalf("RenderPolicy: %v", err)
	}

	activityPath := filepath.Join(managedDir, "signal_activity.sh")
	info, err := os.Stat(activityPath)
	if err != nil {
		t.Fatalf("turn-boundary hook script missing: %v", err)
	}
	if info.Mode().Perm() != 0o755 {
		t.Errorf("turn-boundary hook mode = %v, want 0755", info.Mode().Perm())
	}
	script, err := os.ReadFile(activityPath)
	if err != nil {
		t.Fatal(err)
	}
	if string(script) != activityHookScript(session.ActivityURL) {
		t.Errorf("turn-boundary hook is not the activity signaller:\n%s", script)
	}

	want := map[string]string{
		"SessionStart":     filepath.Join(managedDir, "record_session.sh"),
		"UserPromptSubmit": activityPath,
		"Stop":             activityPath,
	}
	hooks := readJSON(t, filepath.Join(managedDir, "managed-settings.json"))["hooks"].(map[string]any)
	for event, script := range want {
		entry, ok := hooks[event].([]any)
		if !ok {
			t.Fatalf("%s not registered: %v", event, hooks[event])
		}
		cmd := entry[0].(map[string]any)["hooks"].([]any)[0].(map[string]any)
		if cmd["type"] != "command" || cmd["command"] != script {
			t.Errorf("%s hook = %v, want the script %q", event, cmd, script)
		}
	}
	// Nothing beyond those three is claimed — a per-tool event (PreToolUse/PostToolUse) here would
	// poke once per tool call instead of once per turn.
	for event := range hooks {
		if _, ok := want[event]; !ok {
			t.Errorf("managed settings claim an unexpected hook event %q: %v", event, hooks[event])
		}
	}
}

// CT-P3-02: the turn-boundary hook is byte-equal to its golden — a bodyless POST to the fixed
// loopback activity URL, guarded on the injected session name, with the reporter's bounded retry and
// no non-zero exit (it must never block a turn).
func TestActivityHookScriptByteEquivalent(t *testing.T) {
	want, err := os.ReadFile(filepath.Join("testdata", "signal_activity.sh.golden"))
	if err != nil {
		t.Fatalf("read activity hook golden: %v", err)
	}
	got := activityHookScript(session.ActivityURL)
	if got != string(want) {
		t.Errorf("activity hook not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", got, string(want))
	}
	if !strings.Contains(got, session.ActivityURL) {
		t.Errorf("activity hook must POST to %q: %q", session.ActivityURL, got)
	}
	if !strings.Contains(got, session.EnvVarSessionName) {
		t.Errorf("activity hook must guard on %s: %q", session.EnvVarSessionName, got)
	}
	for _, want := range []string{`while [ "$i" -lt 5 ]`, "sleep 1", "exit 0"} {
		if !strings.Contains(got, want) {
			t.Errorf("activity hook missing the bounded-retry form %q: %q", want, got)
		}
	}
	if strings.Contains(got, "exit 1") {
		t.Errorf("activity hook must never exit non-zero (it would block the turn): %q", got)
	}
}

// CT-P3-03: the shared-home guard binds the turn-boundary hook too — an operator's own `claude`
// inherits settings.json without a session name and must poke nothing, silently. With the name
// exported the hook POSTs its bodyless signal.
func TestActivityHookGuardAndPost(t *testing.T) {
	posts := make(chan *http.Request, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		posts <- r
	}))
	defer srv.Close()
	// Claude hands the hook its event JSON on stdin; the signal needs none of it.
	body := `{"session_id":"abc","cwd":"/work/proj","hook_event_name":"Stop"}`

	if err := runScript(t, "signal_activity.sh", activityHookScript(srv.URL), "", body); err != nil {
		t.Errorf("hook must exit 0 with the session name unset: %v", err)
	}
	select {
	case got := <-posts:
		t.Errorf("hook must not signal without a session name; got %s %s", got.Method, got.URL.Path)
	default:
	}

	if err := runScript(t, "signal_activity.sh", activityHookScript(srv.URL), "claude-1", body); err != nil {
		t.Fatalf("hook with a session name: %v", err)
	}
	select {
	case got := <-posts:
		if got.Method != "POST" {
			t.Errorf("method = %s, want POST", got.Method)
		}
	default:
		t.Errorf("hook did not signal with a session name exported")
	}
}

// innerCommand returns the inner `bash -lc <cmd>` command from a BuildClaudeCommand argv — the
// element immediately after the "-lc" flag. The set-titles chain (WK-02) now trails the inner
// command, so it is no longer the last element and must be located by position, not from the end.
func innerCommand(args []string) string {
	for i, a := range args {
		if a == "-lc" && i+1 < len(args) {
			return args[i+1]
		}
	}
	return ""
}

func TestBuildClaudeCommandFreshVsResume(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{}) // cwd proj, work_root /work

	fresh := BuildClaudeCommand("claude", "", cfg.LaunchCwd(), session.NudgeNone, "", "")
	if got := fresh[:5]; got[0] != "tmux" || got[1] != "new-session" || got[2] != "-d" || got[3] != "-s" || got[4] != "claude" {
		t.Errorf("fresh prefix = %v", got)
	}
	innerFresh := innerCommand(fresh)
	if !strings.Contains(innerFresh, "cd /work/proj") {
		t.Errorf("fresh inner missing cd: %q", innerFresh)
	}
	if !strings.Contains(innerFresh, "claude --dangerously-skip-permissions") {
		t.Errorf("fresh inner missing claude cmd: %q", innerFresh)
	}
	if strings.Contains(innerFresh, "--resume") {
		t.Errorf("fresh inner should not resume: %q", innerFresh)
	}

	resume := BuildClaudeCommand("claude-2", "8c1f-abc", cfg.LaunchCwd(), session.NudgeNone, "", "")
	if resume[4] != "claude-2" {
		t.Errorf("resume tmux name = %q, want claude-2", resume[4])
	}
	innerResume := innerCommand(resume)
	if !strings.Contains(innerResume, "claude --resume 8c1f-abc --dangerously-skip-permissions") {
		t.Errorf("resume inner = %q", innerResume)
	}
}

// TS-04-01 (WK-04): BuildClaudeCommand cd's to the given cwd VERBATIM (no WorkRoot join).
func TestBuildClaudeCommandCdsToCwdVerbatim(t *testing.T) {
	cmd := BuildClaudeCommand("claude", "", "/work/DesignAssistant", session.NudgeNone, "", "")
	inner := innerCommand(cmd)
	if !strings.Contains(inner, "cd /work/DesignAssistant") {
		t.Errorf("inner = %q, want cd /work/DesignAssistant verbatim", inner)
	}
}

// TS-04-02 (RE-06): a non-/work cwd cd's verbatim — never /work/home/me.
func TestBuildClaudeCommandCdsToNonWorkCwd(t *testing.T) {
	cmd := BuildClaudeCommand("claude", "", "/home/me", session.NudgeNone, "", "")
	inner := innerCommand(cmd)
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

	cmd := BuildClaudeCommand("claude-2", "", cfg.LaunchCwd(), session.NudgeNone, "", "")
	inner := innerCommand(cmd)
	want := "export " + session.EnvVarSessionName + "=" + shellQuote("claude-2")
	if !strings.Contains(inner, want) {
		t.Errorf("inner command must export the per-session name (%q): %q", want, inner)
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
	if _, err := l.LaunchSession("claude-2", "", cfg.LaunchCwd(), session.NudgeNone); err != nil {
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
	inner := innerCommand(spec.Args)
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
	if _, err := l.LaunchSession("claude", "", chosen, session.NudgeNone); err != nil {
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
	SeedProjectTrust(cfg, "/home/me")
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
	fellBack, err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd(), session.NudgeNone)
	if err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if fellBack {
		t.Error("fellBack = true, want false (the resume survived)")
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
	fellBack, err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd(), session.NudgeNone)
	if err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if !fellBack {
		t.Error("fellBack = false, want true (the fresh fallback is what runs)")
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
	_, err := l.LaunchSession("claude", "", cfg.LaunchCwd(), session.NudgeNone)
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
	_, err := l.LaunchSession("claude", "sess-1", cfg.LaunchCwd(), session.NudgeNone)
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
	if _, err := l.LaunchSession("claude", "", cfg.LaunchCwd(), session.NudgeNone); err != nil {
		t.Fatalf("LaunchSession: %v", err)
	}
	if len(run.calls) != 0 {
		t.Errorf("calls = %d, want 0 (left running session alone)", len(run.calls))
	}
}

// --- the optimistic create split: SpawnSession (no waiting) + AwaitSurvival (the poll) ---

// failingRunner fails every command — the tmux SPAWN itself failing, the create path's one hard
// failure (the manager maps it to 500 with no row persisted).
type failingRunner struct{ calls int }

func (r *failingRunner) Run(spec wexec.Spec) (string, error) {
	r.calls++
	return "", fmt.Errorf("tmux: no server running")
}

// SpawnSession launches fresh and returns WITHOUT consulting the survival poll at all (the whole
// point: the create path no longer pays the settle window). surviveOverride is wired to fail the test
// if the spawn touches it.
func TestSpawnSessionLaunchesFreshWithoutPolling(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir()})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false }
	l.surviveOverride = func() bool {
		t.Error("SpawnSession must NOT block on the survival poll — that is AwaitSurvival's job")
		return true
	}

	if err := l.SpawnSession("claude-2", cfg.LaunchCwd(), ""); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}
	if len(run.calls) != 1 {
		t.Fatalf("calls = %d, want 1", len(run.calls))
	}
	spec := run.calls[0]
	if spec.Args[4] != "claude-2" {
		t.Errorf("tmux session name = %q, want claude-2", spec.Args[4])
	}
	// A create always launches fresh — never a resume (so there is no fallback to fall back to).
	if strings.Contains(strings.Join(spec.Args, " "), "--resume") {
		t.Errorf("spawn must be fresh, never a resume: %v", spec.Args)
	}
}

// A tmux spawn failure surfaces as an error (the manager persists nothing and 500s).
func TestSpawnSessionPropagatesSpawnFailure(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir()})
	run := &failingRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false }

	if err := l.SpawnSession("claude", cfg.LaunchCwd(), ""); err == nil {
		t.Fatalf("SpawnSession must return the tmux spawn error")
	}
	if run.calls != 1 {
		t.Errorf("calls = %d, want 1 (one spawn attempt, no retry)", run.calls)
	}
}

// Skip-if-alive still holds on the spawn path (an already-running session is left alone).
func TestSpawnSessionSkipsWhenAlreadyRunning(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return true }

	if err := l.SpawnSession("claude", cfg.LaunchCwd(), ""); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}
	if len(run.calls) != 0 {
		t.Errorf("calls = %d, want 0 (left the running session alone)", len(run.calls))
	}
}

// V21/D138: the spawn path seeds the per-project trust flags for the CHOSEN launch cwd, exactly as the
// blocking LaunchSession does — only the WAITING moved to the background, not the pre-launch work.
func TestSpawnSessionSeedsChosenCwdTrust(t *testing.T) {
	home := t.TempDir()
	chosen := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.tmuxAlive = func(string) bool { return false }

	if err := l.SpawnSession("claude", chosen, ""); err != nil {
		t.Fatalf("SpawnSession: %v", err)
	}
	projects := readJSON(t, filepath.Join(home, ".claude.json"))["projects"].(map[string]any)
	proj, ok := projects[chosen].(map[string]any)
	if !ok {
		t.Fatalf("chosen-cwd project entry missing: %v", projects)
	}
	if proj["hasTrustDialogAccepted"] != true || proj["hasCompletedProjectOnboarding"] != true {
		t.Errorf("trust flags not seeded for the chosen cwd on the spawn path (V21): %v", proj)
	}
}

// AwaitSurvival is the settle-window poll, run on the manager's background watch: it reports the death
// of a collapsed session and NEVER relaunches (a fresh Claude that dies is a death to reap, not a
// resume to fall back from). The clock is faked, so the poll never sleeps.
func TestAwaitSurvivalReportsDeathAndNeverRelaunches(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	run := &captureRunner{}
	l := NewLauncher(cfg, run)
	l.newClock = func() clock { return &fakeClock{} }
	l.tmuxAlive = func(string) bool { return false } // collapsed right after the spawn

	if l.AwaitSurvival("claude") {
		t.Errorf("AwaitSurvival = true, want false (the session died in the settle window)")
	}
	if len(run.calls) != 0 {
		t.Errorf("calls = %d, want 0 (AwaitSurvival must never relaunch)", len(run.calls))
	}
}

func TestAwaitSurvivalTrueWhenSessionStaysUp(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	l := NewLauncher(cfg, &captureRunner{})
	l.newClock = func() clock { return &fakeClock{} }
	l.tmuxAlive = func(string) bool { return true }

	if !l.AwaitSurvival("claude") {
		t.Errorf("AwaitSurvival = false, want true (the session stayed alive across the window)")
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
