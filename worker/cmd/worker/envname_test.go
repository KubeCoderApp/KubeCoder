package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
)

// TS-03-01: a Config with EnvName set and EnvNamePath pointed at a t.TempDir() path writes the
// env-name file with "<name>\n".
func TestEstablishEnvNameWritesWhenSet(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kubecoder", "env-name")
	cfg := &config.Config{EnvName: "my-env", EnvNamePath: path}

	establishEnvName(cfg)

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read env-name file: %v", err)
	}
	if string(data) != "my-env\n" {
		t.Errorf("file content = %q, want %q", string(data), "my-env\n")
	}
}

// TS-03-02: a Config with EnvName empty and a pre-existing file at the temp path removes it.
func TestEstablishEnvNameRemovesWhenUnset(t *testing.T) {
	path := filepath.Join(t.TempDir(), "env-name")
	if err := os.WriteFile(path, []byte("stale\n"), 0o644); err != nil {
		t.Fatalf("seed env-name file: %v", err)
	}
	cfg := &config.Config{EnvName: "", EnvNamePath: path}

	establishEnvName(cfg)

	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("env-name file still present after an unset establish (stat err = %v)", err)
	}
}

// TS-03-03: an EnvNamePath whose parent cannot be created is NON-fatal — establishEnvName logs and
// returns normally (it has no return value to propagate; the failure must not brick startup). A
// regular-file ancestor makes the underlying Write fail.
func TestEstablishEnvNameUnwritableIsNonFatal(t *testing.T) {
	dir := t.TempDir()
	blocker := filepath.Join(dir, "blocker")
	if err := os.WriteFile(blocker, []byte("x"), 0o644); err != nil {
		t.Fatalf("write blocker: %v", err)
	}
	cfg := &config.Config{EnvName: "x", EnvNamePath: filepath.Join(blocker, "env-name")}

	// Must not panic / must return; the establish is fire-and-forget. The failure is logged via
	// slog.Warn; the test asserts the call completes without propagating an error.
	establishEnvName(cfg)
}
