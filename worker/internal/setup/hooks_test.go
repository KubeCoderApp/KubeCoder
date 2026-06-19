package setup

import (
	"os"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

func TestSetupHooksNoCommandsNoOp(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{})
	rec := &recordingRunner{}
	if err := RunSetupHooks(cfg, rec); err != nil {
		t.Fatalf("RunSetupHooks: %v", err)
	}
	if len(rec.specs) != 0 {
		t.Errorf("expected no exec calls, got %v", rec.lines())
	}
}

func TestSetupHooksMissingCwdErrors(t *testing.T) {
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root})
	cfg.Env.Cwd = "does-not-exist"
	cfg.Env.Setup = []string{"echo hi"}
	rec := &recordingRunner{}
	err := RunSetupHooks(cfg, rec)
	if err == nil {
		t.Fatalf("expected error for missing cwd")
	}
	if !strings.Contains(err.Error(), cfg.LaunchCwd()) {
		t.Errorf("error %q should name the cwd %q", err.Error(), cfg.LaunchCwd())
	}
}

func TestSetupHooksRunCommandsInCwd(t *testing.T) {
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root})
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	cfg.Env.Setup = []string{"uv sync", "make build"}
	rec := &recordingRunner{}
	if err := RunSetupHooks(cfg, rec); err != nil {
		t.Fatalf("RunSetupHooks: %v", err)
	}
	if len(rec.specs) != 2 {
		t.Fatalf("expected 2 calls, got %d", len(rec.specs))
	}
	for i, want := range []string{"uv sync", "make build"} {
		spec := rec.specs[i]
		if !spec.Shell {
			t.Errorf("call %d should be shell mode", i)
		}
		if spec.Cwd != cfg.LaunchCwd() {
			t.Errorf("call %d cwd = %q, want %q", i, spec.Cwd, cfg.LaunchCwd())
		}
		if spec.Args[0] != want {
			t.Errorf("call %d cmd = %q, want %q", i, spec.Args[0], want)
		}
		if !hasHomeOverride(spec.Env, cfg.Home) {
			t.Errorf("call %d env missing HOME=%s override", i, cfg.Home)
		}
	}
}

func TestSetupHooksNonZeroExitErrors(t *testing.T) {
	root := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{WorkRoot: root})
	cfg.Env.Cwd = "proj"
	if err := os.MkdirAll(cfg.LaunchCwd(), 0o755); err != nil {
		t.Fatal(err)
	}
	cfg.Env.Setup = []string{"false"}
	rec := &recordingRunner{fail: true}
	if err := RunSetupHooks(cfg, rec); err == nil {
		t.Fatalf("expected error when a command exits non-zero")
	}
}

func hasHomeOverride(env []string, home string) bool {
	want := "HOME=" + home
	for _, kv := range env {
		if kv == want {
			return true
		}
	}
	return false
}
