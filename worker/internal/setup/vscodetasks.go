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

// workspaceTasksPaths returns the deduped set of WORKSPACE .vscode/tasks.json destinations the
// two KubeCoder tasks are written to. VS Code does NOT honour user/global tasks over a remote
// (tunnel) connection, so the tasks must live in a workspace folder VS Code opens. `code tunnel`
// is spawned with no --folder, so the operator may open either the /work root or the primary
// repo dir — hence both LaunchCwd() (/work/<cwd>) and WorkRoot (/work) are written. Both are
// under per-env /work, never the shared home (D061). When Env.Cwd is empty LaunchCwd()==WorkRoot,
// so the set collapses to a single /work/.vscode/tasks.json (no double-write).
func workspaceTasksPaths(cfg *config.Config) []string {
	dirs := []string{cfg.LaunchCwd(), cfg.WorkRoot}
	paths := make([]string, 0, len(dirs))
	seen := map[string]bool{}
	for _, d := range dirs {
		p := filepath.Join(d, ".vscode", "tasks.json")
		if seen[p] {
			continue
		}
		seen[p] = true
		paths = append(paths, p)
	}
	return paths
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

// WriteVSCodeTasks writes the two KubeCoder tasks as WORKSPACE .vscode/tasks.json to every
// deduped destination (workspaceTasksPaths: the launch cwd and the work root, collapsed to one
// when they coincide). Each destination is handled independently: pre-create the directory, read
// the existing file forgivingly (a missing / malformed file is treated as empty), and MERGE — it
// upserts the two KubeCoder tasks by label (idempotent on re-run) while preserving any operator
// tasks. A genuine write/mkdir error is returned so the setup step fails -> /readyz not ready
// (the correct loud failure). Mirrors the settings.json merge in claude.go.
func WriteVSCodeTasks(cfg *config.Config) error {
	for _, path := range workspaceTasksPaths(cfg) {
		if err := writeWorkspaceTasks(path); err != nil {
			return err
		}
		slog.Info("wrote VS Code workspace tasks", "path", path)
	}
	return nil
}

// writeWorkspaceTasks applies the forgiving-read + upsert-by-label + preserve-operator-tasks
// merge to one destination tasks.json (mkdir, read, merge, write).
func writeWorkspaceTasks(path string) error {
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

	return writeJSONObject(path, data)
}
