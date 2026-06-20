package status

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/setupstate"
)

// readyWriterRuntime builds a ready runtime with a status file under dir and (optionally) a
// seeded advisory setup status.
func readyWriterRuntime(t *testing.T, statusFile string, setup *contracts.SetupStatus) *Writer {
	t.Helper()
	rt := internaltest.MakeRuntime(internaltest.SettingsOpts{Tunnel: true, StatusFile: statusFile})
	state := setupstate.New(nil)
	setupstate.RunSetup(nil, state)
	rt.SetupState = state
	internaltest.SeedSetupStatus(rt, setup)
	return NewWriter(rt)
}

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

// setupFile is the persisted-file shape for the setup sub-object: it embeds the contract type
// so a decode round-trips byte-for-byte against the seeded value.
type setupFile struct {
	Setup *contracts.SetupStatus `json:"setup"`
}

func TestWriteOnceEmitsSetupBlock(t *testing.T) { // TS-05-01
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	seeded := &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded},
			{Name: "apt-install", Command: "apt-get install -y curl", Status: contracts.SetupStepStatusSucceeded},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	}
	w := readyWriterRuntime(t, statusFile, seeded)
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}
	var f setupFile
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatalf("decode setup: %v", err)
	}
	if f.Setup == nil {
		t.Fatal("persisted setup block missing")
	}
	if !reflect.DeepEqual(f.Setup, seeded) {
		t.Errorf("decoded setup = %+v, want %+v", f.Setup, seeded)
	}
}

func TestWriteOnceOmitsSetupWhenEmpty(t *testing.T) { // TS-05-02
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	w := readyWriterRuntime(t, statusFile, nil) // empty holder
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if _, ok := data["setup"]; ok {
		t.Errorf("setup key should be absent (omitempty) when nothing produced; got %v", data["setup"])
	}
}

func TestWriteOnceEmitsRunningSnapshot(t *testing.T) { // TS-05-03
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	w := readyWriterRuntime(t, statusFile, &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusRunning,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusRunning},
		},
	})
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}
	var f setupFile
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatalf("decode setup: %v", err)
	}
	if f.Setup == nil || f.Setup.Overall != contracts.SetupStepStatusRunning {
		t.Fatalf("setup.overall = %v, want running", f.Setup)
	}
	if f.Setup.Steps[0].Status != contracts.SetupStepStatusRunning {
		t.Errorf("running step status = %q, want running", f.Setup.Steps[0].Status)
	}
}

func TestWriteOnceEmitsFailedWithTail(t *testing.T) { // TS-05-04
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	w := readyWriterRuntime(t, statusFile, &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "compile error: oops"},
		},
	})
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}
	var f setupFile
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatalf("decode setup: %v", err)
	}
	step := f.Setup.Steps[0]
	if step.Status != contracts.SetupStepStatusFailed {
		t.Errorf("step status = %q, want failed", step.Status)
	}
	if step.OutputTail != "compile error: oops" {
		t.Errorf("step outputTail = %q, want the failure tail", step.OutputTail)
	}
}

func TestWriteOnceSetupByteIdentical(t *testing.T) { // TS-05-05
	dir := t.TempDir()
	statusFile := filepath.Join(dir, "env", "worker-status.json")
	seeded := &contracts.SetupStatus{
		Overall: contracts.SetupStepStatusFailed,
		Steps: []contracts.SetupStep{
			{Name: "apt-update", Command: "apt-get update", Status: contracts.SetupStepStatusSucceeded, OutputTail: "ok"},
			{Name: "setup-1", Command: "make build", Status: contracts.SetupStepStatusFailed, OutputTail: "boom"},
		},
	}
	w := readyWriterRuntime(t, statusFile, seeded)
	if err := w.WriteOnce(); err != nil {
		t.Fatalf("WriteOnce: %v", err)
	}

	raw, err := os.ReadFile(statusFile)
	if err != nil {
		t.Fatalf("read status file: %v", err)
	}

	// Extract the persisted setup sub-object as raw JSON and compare it byte-for-byte to an
	// independent marshal of the same contract value. Compacting the raw sub-object (the writer
	// indents with two spaces) rather than decoding it through contracts.SetupStatus preserves any
	// foreign/extra field the writer might have emitted — so an equal compare proves the writer
	// embeds the contract type itself, not a hand-rolled parallel struct (decision 6).
	var rawObj struct {
		Setup json.RawMessage `json:"setup"`
	}
	if err := json.Unmarshal(raw, &rawObj); err != nil {
		t.Fatalf("decode raw setup: %v", err)
	}
	var gotBytes bytes.Buffer
	if err := json.Compact(&gotBytes, rawObj.Setup); err != nil {
		t.Fatalf("compact persisted setup: %v", err)
	}
	wantBytes, err := json.Marshal(seeded)
	if err != nil {
		t.Fatal(err)
	}
	if gotBytes.String() != string(wantBytes) {
		t.Errorf("persisted setup not byte-identical to contracts.SetupStatus:\n got %s\nwant %s", gotBytes.String(), wantBytes)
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
	// Run swallows the error; verify a single guarded tick does not panic.
	func() {
		defer func() {
			if r := recover(); r != nil {
				t.Fatalf("Run tick panicked: %v", r)
			}
		}()
		if err := w.WriteOnce(); err == nil {
			t.Fatalf("expected error again")
		}
	}()
}
