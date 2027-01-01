package config

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
)

const envJSON = `{
  "envId": "pvginkel-designassistant-a3efb1",
  "cwd": "DesignAssistant",
  "github": {"level": "rw"},
  "codeTunnel": {"autoStart": true, "tunnelName": "pvginkel-designassistant-a3efb1"},
  "preamble": {"instructions": "The web app serves on :5000."},
  "instructionSections": [{"name": "postgres", "instructions": "Postgres listens on :5432."}],
  "setup": ["uv sync"],
  "controlPort": 9000
}`

func writeEnvJSON(t *testing.T, body string) string {
	t.Helper()
	dir := t.TempDir()
	p := filepath.Join(dir, "env.json")
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatalf("write env.json: %v", err)
	}
	return p
}

func TestLoadsContractAndPodEnv(t *testing.T) {
	path := writeEnvJSON(t, envJSON)
	cfg, err := Load(map[string]string{
		"KUBECODER_ENV_JSON":         path,
		"KUBECODER_CONTROL_TOKEN":    "tok",
		"KUBECODER_CONTROL_PORT":     "9100", // pod env wins over the contract default
		"HOME":                       "/zfs/env/claude",
		"GH_TOKEN":                   "ghp_x",
		"KUBECODER_ENV_TOKEN":        "pvginkel-designassistant-a3efb1.secret",
		"KUBECODER_CONTROLLER_URL":   "http://kubecoder-controller.kubecoder-prd.svc:8080",
		"KUBECODER_ENVIRONMENT_NAME": "my env",
	})
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Env.EnvId != "pvginkel-designassistant-a3efb1" {
		t.Errorf("envId = %q", cfg.Env.EnvId)
	}
	if cfg.ControlToken != "tok" {
		t.Errorf("control token = %q", cfg.ControlToken)
	}
	// TS-04-01: the two self-action pod-env fields are populated from the injected environ.
	if cfg.SelfActionToken != "pvginkel-designassistant-a3efb1.secret" {
		t.Errorf("self-action token = %q", cfg.SelfActionToken)
	}
	if cfg.ControllerURL != "http://kubecoder-controller.kubecoder-prd.svc:8080" {
		t.Errorf("controller url = %q", cfg.ControllerURL)
	}
	// TS-02-01: KUBECODER_ENVIRONMENT_NAME populates EnvName from the injected environ.
	if cfg.EnvName != "my env" {
		t.Errorf("env name = %q, want %q", cfg.EnvName, "my env")
	}
	// TS-02-03: the EnvNamePath field defaults to envname.DefaultPath (the production path).
	if cfg.EnvNamePath != envname.DefaultPath {
		t.Errorf("env name path = %q, want %q (the const default)", cfg.EnvNamePath, envname.DefaultPath)
	}
	// The web editor's socket sits in the per-pod worker-scratch folder.
	if cfg.EditorSocket != "/run/kubecoder/editor.sock" {
		t.Errorf("editor socket = %q, want /run/kubecoder/editor.sock", cfg.EditorSocket)
	}
	// Its gate takes the port beside the worker's three.
	if cfg.EditorGatePort != 44558 {
		t.Errorf("editor gate port = %d, want 44558", cfg.EditorGatePort)
	}
	if cfg.ControlPort != 9100 {
		t.Errorf("control port = %d, want 9100 (env var wins)", cfg.ControlPort)
	}
	if cfg.Home != "/zfs/env/claude" {
		t.Errorf("home = %q", cfg.Home)
	}
	if cfg.GhToken != "ghp_x" {
		t.Errorf("gh token = %q", cfg.GhToken)
	}
	if cfg.LaunchCwd() != "/work/DesignAssistant" {
		t.Errorf("launch cwd = %q", cfg.LaunchCwd())
	}
	if !cfg.TunnelEnabled() {
		t.Errorf("tunnel should be enabled")
	}
	// The retired preamble.facts is gone; the strict decode now carries the env-level
	// instructions string plus the per-service/tool instructionSections list.
	if cfg.Env.Preamble == nil || cfg.Env.Preamble.Instructions != "The web app serves on :5000." {
		t.Errorf("preamble instructions = %+v, want %q", cfg.Env.Preamble, "The web app serves on :5000.")
	}
	if len(cfg.Env.InstructionSections) != 1 ||
		cfg.Env.InstructionSections[0].Name != "postgres" ||
		cfg.Env.InstructionSections[0].Instructions != "Postgres listens on :5432." {
		t.Errorf("instructionSections = %+v, want one {postgres, Postgres listens on :5432.}", cfg.Env.InstructionSections)
	}
}

func TestPortFallsBackToContract(t *testing.T) {
	path := writeEnvJSON(t, envJSON)
	cfg, err := Load(map[string]string{"KUBECODER_ENV_JSON": path})
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.ControlPort != 9000 {
		t.Errorf("control port = %d, want 9000 (from env.json controlPort)", cfg.ControlPort)
	}
	if cfg.ControlToken != "" {
		t.Errorf("control token = %q, want empty", cfg.ControlToken)
	}
	// TS-04-02: the two self-action fields default to empty when their env vars are unset.
	if cfg.SelfActionToken != "" {
		t.Errorf("self-action token = %q, want empty (unset default)", cfg.SelfActionToken)
	}
	if cfg.ControllerURL != "" {
		t.Errorf("controller url = %q, want empty (unset default)", cfg.ControllerURL)
	}
	// TS-02-02: with KUBECODER_ENVIRONMENT_NAME absent, EnvName defaults to "" (the controller
	// omits the var entirely when unset) — and EnvNamePath still defaults to the const path.
	if cfg.EnvName != "" {
		t.Errorf("env name = %q, want empty (unset default)", cfg.EnvName)
	}
	if cfg.EnvNamePath != envname.DefaultPath {
		t.Errorf("env name path = %q, want %q (the const default)", cfg.EnvNamePath, envname.DefaultPath)
	}
	// TS-02-01: with no KUBECODER_WORK_ROOT in the environ, WorkRoot still defaults to /work (the
	// status-file field/env var are gone, but WorkRoot resolution is unchanged).
	if cfg.WorkRoot != DefaultWorkRoot {
		t.Errorf("work root = %q, want %q (default)", cfg.WorkRoot, DefaultWorkRoot)
	}
}

// TS-02-01: KUBECODER_WORK_ROOT still overrides the WorkRoot default; the removed
// KUBECODER_STATUS_FILE is no longer read (Config has no StatusFile field).
func TestWorkRootOverride(t *testing.T) {
	path := writeEnvJSON(t, envJSON)
	cfg, err := Load(map[string]string{
		"KUBECODER_ENV_JSON":  path,
		"KUBECODER_WORK_ROOT": "/custom/root",
	})
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.WorkRoot != "/custom/root" {
		t.Errorf("work root = %q, want /custom/root (env override)", cfg.WorkRoot)
	}
}

func TestPortDefaultsTo44555(t *testing.T) {
	// No controlPort in env.json and no port env var -> default.
	var m map[string]any
	if err := json.Unmarshal([]byte(envJSON), &m); err != nil {
		t.Fatal(err)
	}
	delete(m, "controlPort")
	body, _ := json.Marshal(m)
	path := writeEnvJSON(t, string(body))

	cfg, err := Load(map[string]string{"KUBECODER_ENV_JSON": path})
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.ControlPort != DefaultControlPort {
		t.Errorf("control port = %d, want %d (0 -> default)", cfg.ControlPort, DefaultControlPort)
	}
}

func TestTunnelDisabledWhenAbsent(t *testing.T) {
	var m map[string]any
	if err := json.Unmarshal([]byte(envJSON), &m); err != nil {
		t.Fatal(err)
	}
	delete(m, "codeTunnel")
	body, _ := json.Marshal(m)
	path := writeEnvJSON(t, string(body))

	cfg, err := Load(map[string]string{"KUBECODER_ENV_JSON": path})
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.TunnelEnabled() {
		t.Errorf("tunnel should be disabled when codeTunnel absent")
	}
}

func TestStrictDecodeRejectsUnknownKey(t *testing.T) {
	var m map[string]any
	if err := json.Unmarshal([]byte(envJSON), &m); err != nil {
		t.Fatal(err)
	}
	m["bogusUnknownKey"] = "x"
	body, _ := json.Marshal(m)
	path := writeEnvJSON(t, string(body))

	_, err := Load(map[string]string{"KUBECODER_ENV_JSON": path})
	if err == nil {
		t.Fatalf("expected strict-decode error for unknown key, got nil")
	}
}

func TestVscodeSharedDirDerivation(t *testing.T) {
	cfg := &Config{Home: "/zfs/env/claude"}
	if got, want := cfg.VscodeSharedDir(), "/zfs/env/claude/.vscode-cli-shared"; got != want {
		t.Errorf("vscode shared dir = %q, want %q", got, want)
	}
}

func TestServeWebDirDerivation(t *testing.T) {
	// Empty when the per-pod CLI data dir is unset: the CLI's fallback is in the shared home.
	if got := (&Config{Home: "/zfs/env/claude"}).ServeWebDir(); got != "" {
		t.Errorf("serve-web dir = %q, want empty when VscodeDataDir unset", got)
	}
	cfg := &Config{Home: "/zfs/env/claude", VscodeDataDir: "/zfs/env/claude/.vscode-cli-data"}
	if got, want := cfg.ServeWebDir(), "/zfs/env/claude/.vscode-cli-data/serve-web"; got != want {
		t.Errorf("serve-web dir = %q, want %q", got, want)
	}
}

func TestEditorTokenPathDerivation(t *testing.T) {
	// Empty when the per-pod CLI data dir is unset: the token is never kept in the shared home.
	if got := (&Config{Home: "/zfs/env/claude"}).EditorTokenPath(); got != "" {
		t.Errorf("editor token path = %q, want empty when VscodeDataDir unset", got)
	}
	cfg := &Config{Home: "/zfs/env/claude", VscodeDataDir: "/zfs/env/claude/.vscode-cli-data"}
	if got, want := cfg.EditorTokenPath(), "/zfs/env/claude/.vscode-cli-data/kubecoder-editor-token"; got != want {
		t.Errorf("editor token path = %q, want %q", got, want)
	}
}

func TestVscodeServerDirDerivation(t *testing.T) {
	// Empty when the per-pod CLI data dir is unset (no redirect target).
	if got := (&Config{Home: "/zfs/env/claude"}).VscodeServerDir(); got != "" {
		t.Errorf("vscode server dir = %q, want empty when VscodeDataDir unset", got)
	}
	// Dedicated persistent dir that cannot collide with ~/.vscode-server or ~/.vscode-cli-shared.
	cfg := &Config{Home: "/zfs/env/claude", VscodeDataDir: "/data"}
	if got, want := cfg.VscodeServerDir(), "/zfs/env/claude/.vscode-cli-servers"; got != want {
		t.Errorf("vscode server dir = %q, want %q", got, want)
	}
}

// TS-01-01 (WK-01): an absolute cwd resolves verbatim through ResolveLaunchCwd and LaunchCwd — no
// /work/work double-join (the explicit IsAbs check, #80).
func TestResolveLaunchCwdAbsoluteVerbatim(t *testing.T) {
	if got := ResolveLaunchCwd("/work", "/work/DesignAssistant"); got != "/work/DesignAssistant" {
		t.Errorf("ResolveLaunchCwd(/work, /work/DesignAssistant) = %q, want /work/DesignAssistant verbatim", got)
	}
	// An absolute env.cwd must NOT be re-rooted to /work/work/... via LaunchCwd either.
	cfg := &Config{WorkRoot: "/work"}
	cfg.Env.Cwd = "/work/DesignAssistant"
	if got := cfg.LaunchCwd(); got != "/work/DesignAssistant" {
		t.Errorf("LaunchCwd() = %q, want /work/DesignAssistant verbatim (no /work/work double-join)", got)
	}
}

// TS-01-02 (WK-02, seam 1): a relative cwd is joined onto WorkRoot exactly once via ResolveLaunchCwd
// and LaunchCwd.
func TestResolveLaunchCwdRelativeJoinsOnce(t *testing.T) {
	if got := ResolveLaunchCwd("/work", "DesignAssistant"); got != "/work/DesignAssistant" {
		t.Errorf("ResolveLaunchCwd(/work, DesignAssistant) = %q, want /work/DesignAssistant", got)
	}
	cfg := &Config{WorkRoot: "/work"}
	cfg.Env.Cwd = "DesignAssistant"
	if got := cfg.LaunchCwd(); got != "/work/DesignAssistant" {
		t.Errorf("LaunchCwd() = %q, want /work/DesignAssistant (single WorkRoot join)", got)
	}
	// An empty env.cwd takes the same Join branch (no special-case guard) and yields WorkRoot cleaned.
	cfg.Env.Cwd = ""
	if got := cfg.LaunchCwd(); got != "/work" {
		t.Errorf("LaunchCwd() with empty env.cwd = %q, want /work", got)
	}
}
