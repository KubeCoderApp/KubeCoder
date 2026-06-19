package setup

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// workspaceTaskPath is one destination's .vscode/tasks.json under dir.
func workspaceTaskPath(dir string) string {
	return filepath.Join(dir, ".vscode", "tasks.json")
}

// readTasksAt reads + decodes a workspace .vscode/tasks.json at dir.
func readTasksAt(t *testing.T, dir string) map[string]any {
	t.Helper()
	data, err := os.ReadFile(workspaceTaskPath(dir))
	if err != nil {
		t.Fatalf("read tasks.json under %s: %v", dir, err)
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

// countLabel returns how many times label appears in the file.
func countLabel(labels []string, label string) int {
	n := 0
	for _, l := range labels {
		if l == label {
			n++
		}
	}
	return n
}

// TS-03-01: Env.Cwd non-empty -> BOTH <WorkRoot>/proj/.vscode/tasks.json AND
// <WorkRoot>/.vscode/tasks.json exist, each with version 2.0.0 and the two correctly-labelled
// tasks invoking the worker binary modes.
func TestWriteVSCodeTasksBothWorkspacePaths(t *testing.T) {
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), WorkRoot: workRoot})
	cfg.Env.Cwd = "proj"

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}

	for _, dir := range []string{filepath.Join(workRoot, "proj"), workRoot} {
		m := readTasksAt(t, dir)
		if m["version"] != "2.0.0" {
			t.Errorf("%s: version = %v, want 2.0.0", dir, m["version"])
		}
		labels := taskLabels(t, m)
		if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
			t.Fatalf("%s: labels = %v, want both KubeCoder tasks", dir, labels)
		}
		reconnect := findTask(t, m, taskReconnectLabel)
		if reconnect["command"] != WorkerBinary {
			t.Errorf("%s: reconnect command = %v, want %s", dir, reconnect["command"], WorkerBinary)
		}
		if args, _ := reconnect["args"].([]any); len(args) != 1 || args[0] != subcommandReconnect {
			t.Errorf("%s: reconnect args = %v, want [%s]", dir, reconnect["args"], subcommandReconnect)
		}
		start := findTask(t, m, taskStartLabel)
		if args, _ := start["args"].([]any); len(args) != 1 || args[0] != subcommandStart {
			t.Errorf("%s: start args = %v, want [%s]", dir, start["args"], subcommandStart)
		}
	}
}

// TS-03-02: Env.Cwd empty (LaunchCwd==WorkRoot) -> exactly ONE file <WorkRoot>/.vscode/tasks.json
// (no double-write), containing one of each KubeCoder task (no duplicate-task churn).
func TestWriteVSCodeTasksCollapsesWhenCwdEmpty(t *testing.T) {
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), WorkRoot: workRoot})
	cfg.Env.Cwd = ""

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}

	if got := workspaceTasksPaths(cfg); len(got) != 1 {
		t.Fatalf("workspaceTasksPaths = %v, want exactly one (collapsed)", got)
	}
	labels := taskLabels(t, readTasksAt(t, workRoot))
	if countLabel(labels, taskReconnectLabel) != 1 || countLabel(labels, taskStartLabel) != 1 {
		t.Fatalf("labels = %v, want one of each KubeCoder task (no duplicate churn)", labels)
	}
}

// TS-03-03: a pre-existing operator task at a destination survives the merge alongside the two
// KubeCoder tasks.
func TestWriteVSCodeTasksMergePreservesOperatorTask(t *testing.T) {
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), WorkRoot: workRoot})
	cfg.Env.Cwd = ""

	path := workspaceTaskPath(workRoot)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	existing := `{"version":"2.0.0","tasks":[{"label":"My build","type":"shell","command":"make"}]}`
	if err := os.WriteFile(path, []byte(existing), 0o644); err != nil {
		t.Fatal(err)
	}

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	labels := taskLabels(t, readTasksAt(t, workRoot))
	if !contains(labels, "My build") {
		t.Errorf("labels = %v, operator task 'My build' must survive", labels)
	}
	if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
		t.Errorf("labels = %v, want both KubeCoder tasks present", labels)
	}
}

// TS-03-04: a re-run is idempotent per destination — each file has exactly one Reconnect and one
// Start task (upsert by label).
func TestWriteVSCodeTasksIdempotent(t *testing.T) {
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), WorkRoot: workRoot})
	cfg.Env.Cwd = "proj"

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("first WriteVSCodeTasks: %v", err)
	}
	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("second WriteVSCodeTasks: %v", err)
	}
	for _, dir := range []string{filepath.Join(workRoot, "proj"), workRoot} {
		labels := taskLabels(t, readTasksAt(t, dir))
		if countLabel(labels, taskReconnectLabel) != 1 || countLabel(labels, taskStartLabel) != 1 {
			t.Fatalf("%s: after re-run labels = %v, want one of each (idempotent)", dir, labels)
		}
	}
}

// TS-03-05: a malformed pre-existing tasks.json at a destination is treated as empty (forgiving
// read), then the two tasks are written.
func TestWriteVSCodeTasksMalformed(t *testing.T) {
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: t.TempDir(), WorkRoot: workRoot})
	cfg.Env.Cwd = ""

	path := workspaceTaskPath(workRoot)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("{ this is not json"), 0o644); err != nil {
		t.Fatal(err)
	}

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	labels := taskLabels(t, readTasksAt(t, workRoot))
	if !contains(labels, taskReconnectLabel) || !contains(labels, taskStartLabel) {
		t.Fatalf("labels = %v, want both KubeCoder tasks after forgiving read", labels)
	}
}

// TS-03-06: the global-user delivery is removed — NO file is created at
// <Home>/.vscode-server/data/User/tasks.json.
func TestWriteVSCodeTasksNoGlobalUserFile(t *testing.T) {
	home := t.TempDir()
	workRoot := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Home: home, WorkRoot: workRoot})
	cfg.Env.Cwd = "proj"

	if err := WriteVSCodeTasks(cfg); err != nil {
		t.Fatalf("WriteVSCodeTasks: %v", err)
	}
	globalPath := filepath.Join(home, ".vscode-server", "data", "User", "tasks.json")
	if _, err := os.Stat(globalPath); !os.IsNotExist(err) {
		t.Fatalf("global-user tasks.json must NOT be written, stat(%s) err = %v", globalPath, err)
	}
}
