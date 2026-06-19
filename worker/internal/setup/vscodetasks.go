package setup

import (
	"log/slog"
	"os"
	"path/filepath"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// WorkerBinary is the in-pod path the worker binary is mapped to (D036); the two VS Code tasks
// invoke it with a subcommand.
const WorkerBinary = "/opt/kubecoder-worker/worker"

// The two VS Code task labels (F1 -> Run Task) and the worker-binary subcommands they invoke.
// The subcommand strings must match cmd/worker's dispatch (reconnect / start-session).
const (
	taskReconnectLabel  = "Reconnect Claude"
	taskStartLabel      = "Start a new session"
	subcommandReconnect = "reconnect"
	subcommandStart     = "start-session"
)

// vscodeUserTasksPath is the global user-level tasks.json the VS Code tunnel server reads
// (D041/D061: .vscode-server lives in the shared ZFS home, not a per-pod overlay). Pinned to
// one helper so the path stays consistent (LV-02 confirms the live tunnel server reads it).
func vscodeUserTasksPath(home string) string {
	return filepath.Join(home, ".vscode-server", "data", "User", "tasks.json")
}

// kubecoderTask builds one KubeCoder task definition (a shell task invoking the worker binary
// with a subcommand). The presentation surfaces a dedicated, focused interactive terminal — the
// picker needs a real PTY. NOTE: the exact presentation/type keys that yield an interactive PTY
// inside a `code tunnel` task terminal are a best-effort guess to be CONFIRMED under LV-02 (no
// live VS Code in the sandbox); the no-TTY fallback covers a non-PTY task terminal until then.
func kubecoderTask(label, subcommand string) map[string]any {
	return map[string]any{
		"label":   label,
		"type":    "shell",
		"command": WorkerBinary,
		"args":    []any{subcommand},
		"presentation": map[string]any{
			"reveal":           "always",
			"panel":            "dedicated",
			"focus":            true,
			"echo":             false,
			"showReuseMessage": false,
			"clear":            true,
		},
		"problemMatcher": []any{},
	}
}

// WriteVSCodeTasks writes the two KubeCoder tasks to the global user-level
// <Home>/.vscode-server/data/User/tasks.json (split 2). It pre-creates the directory, reads the
// existing file forgivingly (a missing / malformed file is treated as empty), and MERGES — it
// upserts the two KubeCoder tasks by label (idempotent on re-run) while preserving any operator
// tasks. A genuine write/mkdir error is returned so the setup step fails -> /readyz not ready
// (the correct loud failure). Mirrors the settings.json merge in claude.go.
func WriteVSCodeTasks(cfg *config.Config) error {
	path := vscodeUserTasksPath(cfg.Home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}

	data := readJSONObject(path)
	data["version"] = "2.0.0"

	// Read the existing tasks array (forgiving: a non-array / absent value -> empty), drop any
	// prior KubeCoder tasks (upsert by label), keep every operator task, then append ours.
	var merged []any
	if existing, ok := data["tasks"].([]any); ok {
		for _, raw := range existing {
			if task, ok := raw.(map[string]any); ok {
				if label, _ := task["label"].(string); label == taskReconnectLabel || label == taskStartLabel {
					continue // a prior KubeCoder task — re-upserted below
				}
			}
			merged = append(merged, raw)
		}
	}
	merged = append(merged,
		kubecoderTask(taskReconnectLabel, subcommandReconnect),
		kubecoderTask(taskStartLabel, subcommandStart),
	)
	data["tasks"] = merged

	if err := writeJSONObject(path, data); err != nil {
		return err
	}
	slog.Info("wrote VS Code user tasks", "path", path)
	return nil
}
