package setup

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// readTasks reads + decodes <home>/.vscode-server/data/User/tasks.json.
func readTasks(t *testing.T, home string) map[string]any {
	t.Helper()
	data, err := os.ReadFile(vscodeUserTasksPath(home))
	if err != nil {
		t.Fatalf("read tasks.json: %v", err)
	}
	var m map[string]any
	if err := json.Unmarshal(data, &m); err != nil {
		t.Fatalf("decode tasks.json %q: %v", string(data), err)
	}
	return m
}

// taskLabels returns the labels of every task in the file (order preserved).
func taskLabels(t *testing.T, m map[string]any) []string {
	t.Helper()
	tasks, ok := m["tasks"].([]any)
	if !ok {
		t.Fatalf("tasks is not an array: %v", m["tasks"])
	}
	var labels []string
	for _, raw := range tasks {
		task, _ := raw.(map[string]any)
		label, _ := task["label"].(string)
		labels = append(labels, label)
	}
	return labels
}

func contains(s []string, want string) bool {
	for _, v := range s {
		if v == want {
			return true
		}
	}
	return false
}

// findTask returns the task map with the given label.
func findTask(t *testing.T, m map[string]any, label string) map[string]any {
	t.Helper()
	for _, raw := range m["tasks"].([]any) {
		task, _ := raw.(map[string]any)
		if l, _ := task["label"].(string); l == label {
			return task
		}
	}
	t.Fatalf("no task labelled %q", label)
	return nil
}

// TS-07-01: no existing tasks.json -> the file is created with version 2.0.0 and the two
// correctly-labelled tasks invoking the binary modes.
func TestWriteVSCodeTasksFresh(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir()})
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	m := readTasks(t, cfg.Home)
	if m["version"] != "2.0.0" {
		t.Errorf("version = %v, want 2.0.0", m["version"])
	}
	labels := taskLabels(t, m)
	if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
		t.Fatalf("labels = %v, want both KubeCoder tasks", labels)
	}

	reconnect := findTask(t, m, taskReconnectLabel)
	if reconnect["command"] != WorkerBinary {
		t.Errorf("reconnect command = %v, want %s", reconnect["command"], WorkerBinary)
	}
	if args, _ := reconnect["args"].([]any); len(args) != 1 || args[0] != subcommandReconnect {
		t.Errorf("reconnect args = %v, want [%s]", reconnect["args"], subcommandReconnect)
	}
	start := findTask(t, m, taskStartLabel)
	if args, _ := start["args"].([]any); len(args) != 1 || args[0] != subcommandStart {
		t.Errorf("start args = %v, want [%s]", start["args"], subcommandStart)
	}
}

// TS-07-02: an existing non-KubeCoder task survives the merge alongside the two KubeCoder tasks.
func TestWriteVSCodeTasksMergePreservesOperatorTask(t *testing.T) {
	home := t.TempDir()
	path := vscodeUserTasksPath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	existing := `{"version":"2.0.0","tasks":[{"label":"My build","type":"shell","command":"make"}]}`
	if err := os.WriteFile(path, []byte(existing), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	labels := taskLabels(t, readTasks(t, home))
	if !contains(labels, "My build") {
		t.Errorf("labels = %v, operator task 'My build' must survive", labels)
	}
	if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
		t.Errorf("labels = %v, want both KubeCoder tasks present", labels)
	}
}

// TS-07-03: a re-run is idempotent — the two KubeCoder tasks are not duplicated (upsert by label).
func TestWriteVSCodeTasksIdempotent(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir()})
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("first WriteVSCodeTasks: %v", err)
	}
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("second WriteVSCodeTasks: %v", err)
	}
	labels := taskLabels(t, readTasks(t, cfg.Home))
	reconnect, start := 0, 0
	for _, l := range labels {
		switch l {
		case taskReconnectLabel:
			reconnect++
		case taskStartLabel:
			start++
		}
	}
	if reconnect != 1 || start != 1 {
		t.Fatalf("after re-run: reconnect=%d start=%d, want 1 each (idempotent)", reconnect, start)
	}
}

// TS-07-04: a malformed existing file is treated as empty (forgiving read), then the two tasks
// are written.
func TestWriteVSCodeTasksMalformed(t *testing.T) {
	home := t.TempDir()
	path := vscodeUserTasksPath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("{ this is not json"), 0o644); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	labels := taskLabels(t, readTasks(t, home))
	if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
		t.Fatalf("labels = %v, want both KubeCoder tasks after forgiving read", labels)
	}
}

// TS-07-05: .vscode-server/data/User does not exist -> WriteVSCodeTasks pre-creates it.
func TestWriteVSCodeTasksPreCreatesDir(t *testing.T) {
	home := t.TempDir()
	if _, err := os.Stat(filepath.Dir(vscodeUserTasksPath(home))); !os.IsNotExist(err) {
		t.Fatalf("precondition: User dir should not exist yet")
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home})
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	if _, err := os.Stat(vscodeUserTasksPath(home)); err != nil {
		t.Fatalf("tasks.json not created: %v", err)
	}
}
