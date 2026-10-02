package confighash

import (
	"os"
	"path/filepath"
	"testing"
)

func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestConfigPath(t *testing.T) {
	if got, want := ConfigPath("/work/Repo"), "/work/Repo/.kubecoder/config.yaml"; got != want {
		t.Errorf("ConfigPath = %q, want %q", got, want)
	}
}

func TestUnchangedFileIsNotChanged(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "work", ".kubecoder", "config.yaml")
	rec := filepath.Join(dir, "run", "config-hash")
	writeFile(t, cfg, "uses: []\n")

	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("Establish: %v", err)
	}
	if Changed(cfg, rec) {
		t.Error("Changed = true for an untouched config.yaml")
	}
}

func TestEditedFileIsChanged(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.yaml")
	rec := filepath.Join(dir, "config-hash")
	writeFile(t, cfg, "uses: []\n")
	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("Establish: %v", err)
	}

	writeFile(t, cfg, "uses:\n  - use: python\n")
	if !Changed(cfg, rec) {
		t.Error("Changed = false after an edit")
	}
}

func TestRemovedFileIsChanged(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.yaml")
	rec := filepath.Join(dir, "config-hash")
	writeFile(t, cfg, "uses: []\n")
	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("Establish: %v", err)
	}

	if err := os.Remove(cfg); err != nil {
		t.Fatal(err)
	}
	if !Changed(cfg, rec) {
		t.Error("Changed = false after the recorded config.yaml was removed")
	}
}

// A worker restart inside the same pod must keep the hash the pod started with, so an edit made
// before the restart still warns.
func TestEstablishKeepsAnExistingRecord(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.yaml")
	rec := filepath.Join(dir, "config-hash")
	writeFile(t, cfg, "uses: []\n")
	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("Establish: %v", err)
	}

	writeFile(t, cfg, "uses:\n  - use: python\n")
	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("second Establish: %v", err)
	}
	if !Changed(cfg, rec) {
		t.Error("a second Establish overwrote the startup hash")
	}
}

func TestMissingConfigAtStartRecordsNothing(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.yaml")
	rec := filepath.Join(dir, "config-hash")

	if err := Establish(cfg, rec); err != nil {
		t.Fatalf("Establish with no config.yaml: %v", err)
	}
	if _, err := os.Stat(rec); !os.IsNotExist(err) {
		t.Errorf("a record was written for a missing config.yaml (stat err = %v)", err)
	}

	writeFile(t, cfg, "uses: []\n")
	if Changed(cfg, rec) {
		t.Error("Changed = true with no startup record")
	}
}
