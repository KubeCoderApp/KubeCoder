package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// establishConfigHash records the hash of the PRIMARY checkout's config.yaml (WorkRoot/<env.cwd>), so
// an edit there after startup is what `kc env describe` sees as changed.
func TestEstablishConfigHashRecordsThePrimaryCheckout(t *testing.T) {
	work := t.TempDir()
	cfgPath := filepath.Join(work, "Repo", ".kubecoder", "config.yaml")
	if err := os.MkdirAll(filepath.Dir(cfgPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgPath, []byte("uses: []\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := &config.Config{
		WorkRoot:       work,
		Env:            contracts.WorkerEnvConfig{Cwd: "Repo"},
		ConfigHashPath: filepath.Join(t.TempDir(), "run", "config-hash"),
	}

	establishConfigHash(cfg)

	if _, err := os.Stat(cfg.ConfigHashPath); err != nil {
		t.Fatalf("no hash recorded: %v", err)
	}
	if confighash.Changed(cfgPath, cfg.ConfigHashPath) {
		t.Error("Changed = true right after the establish")
	}
}

// An unwritable record path is NON-fatal: establishConfigHash logs and returns normally.
func TestEstablishConfigHashUnwritableIsNonFatal(t *testing.T) {
	work := t.TempDir()
	cfgPath := filepath.Join(work, "Repo", ".kubecoder", "config.yaml")
	if err := os.MkdirAll(filepath.Dir(cfgPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgPath, []byte("uses: []\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	blocker := filepath.Join(t.TempDir(), "blocker")
	if err := os.WriteFile(blocker, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := &config.Config{
		WorkRoot:       work,
		Env:            contracts.WorkerEnvConfig{Cwd: "Repo"},
		ConfigHashPath: filepath.Join(blocker, "config-hash"),
	}

	establishConfigHash(cfg)
}
