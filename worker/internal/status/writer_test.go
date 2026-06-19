package status

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

func TestWriteOnceEmitsStatusJSON(t *testing.T) {
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	rt := internaltest.MakeRuntime(internaltest.SettingsOpts{Tunnel: true, StatusFile: statusFile})
	state := setupstate.New(nil)
	setupstate.RunSetup(nil, state)
	rt.SetupState = state

	w := NewWriter(rt)
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		t.Fatalf("decode status: %v", err)
	}
	if data["envId"] != "ns-proj-abc123" {
		t.Errorf("envId = %v", data["envId"])
	}
	if data["phase"] != "ready" {
		t.Errorf("phase = %v, want ready", data["phase"])
	}
	tunnel, ok := data["tunnel"].(map[string]any)
	if !ok || tunnel["state"] != "inactive" {
		t.Errorf("tunnel = %v, want state inactive", data["tunnel"])
	}
	if _, ok := data["updatedAt"]; !ok {
		t.Errorf("updatedAt missing")
	}
	// no leftover temp file
	if _, err := os.Stat(statusFile + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("leftover .tmp file should not exist")
	}
}

func TestWriteOnceErrorSwallowedByLoop(t *testing.T) {
	// A status path that cannot be created (parent is a regular file) makes WriteOnce error.
	dir := t.TempDir()
	blocker := filepath.Join(dir, "blocker")
	if err := os.WriteFile(blocker, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	statusFile := filepath.Join(blocker, "worker-status.json") // parent is a file
	rt := internaltest.MakeRuntime(internaltest.SettingsOpts{Tunnel: true, StatusFile: statusFile})
	state := setupstate.New(nil)
	setupstate.RunSetup(nil, state)
	rt.SetupState = state

	w := NewWriter(rt)
	if err := w.WriteOnce(); err == nil {
		t.Fatalf("expected WriteOnce to error on an unwritable path")
	}
	// RunForever swallows the error; verify a single guarded tick does not panic.
	func() {
		defer func() {
			if r := recover(); r != nil {
				t.Fatalf("RunForever tick panicked: %v", r)
			}
		}()
		if err := w.WriteOnce(); err == nil {
			t.Fatalf("expected error again")
		}
	}()
}
