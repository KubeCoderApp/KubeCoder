package vscodeext

import (
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

// InstallInterval is how often the installer rescans the home tier for the server tree it installs
// through. A server appears when the operator connects, so the interval only decides how long the
// pod's first Remote-SSH window waits for its extension.
const InstallInterval = 30 * time.Second

// stagingMarker begins the suffix of a server tree the VS Code CLI is still unpacking: it stages
// `<name>` as `<name>.staging` (CLIs before 1.137) or `<name>.staging-<uuid>` (1.137 and later) and
// renames it to `<name>` when the download completes.
const stagingMarker = ".staging"

// stagedTree reports whether name is a download in flight or abandoned, and returns the `<name>` it
// stages. It is the one staging test: the installer never spends the pod's one attempt on such a
// tree, and the store prune deletes it.
func stagedTree(name string) (string, bool) {
	tree, rest, found := strings.Cut(name, stagingMarker)
	if !found || (rest != "" && !strings.HasPrefix(rest, "-")) {
		return "", false
	}
	return tree, true
}

// lruPath is the VS Code CLI's own recency index under the Remote server root: a JSON array of
// server tree names, most-recent-first. It is an undocumented CLI internal, so it is read as a
// preference and never as a gate.
var lruPath = filepath.Join("cli", "servers", "lru.json")

// serverLayouts match the `code-server` entry point of the two VS Code Remote server layouts,
// relative to ~/.vscode-server: the CLI-managed one a current client installs
// (cli/servers/<quality>-<commit>/server/) and the legacy per-commit one (bin/<commit>/). The tunnel's
// own server tree is NOT under this root — it lives in the per-pod CLI data dir — so these patterns
// select exactly the servers no `code tunnel --install-extension` ever reaches. depth is how many
// directories up from the entry point the tree's own directory sits — the name lru.json orders and
// stagedTree tests.
var serverLayouts = []struct {
	glob  string
	depth int
}{
	{filepath.Join("cli", "servers", "*", "server", "bin", "code-server"), 3},
	{filepath.Join("bin", "*", "bin", "code-server"), 2},
}

// Installer puts the shipped extension into the home tier's VS Code Remote server extensions dir,
// once per pod. Remote-SSH has no install hook of the tunnel's kind — the client downloads its own
// server into ~/.vscode-server and `remote.SSH.defaultExtensions` takes marketplace ids only — so the
// worker waits for a server to appear and runs its `code-server --install-extension` itself. The
// operator installs nothing.
//
// One install serves the whole home: `--install-extension` unpacks into the shared per-home
// ~/.vscode-server/extensions/ directory, which every server under that home reads, including one a
// later VS Code update brings down. So there is nothing to repeat, and no state is kept across pods:
// an extension removed on the VS Code side comes back with an environment restart.
type Installer struct {
	root string
	vsix string
	// present is the resolved vsix's existence: a composed env pod carries the file, a dev `go build`
	// does not, and an absent vsix makes Run a no-op rather than an install of nothing.
	present  bool
	run      wexec.Runner
	interval time.Duration
}

// NewInstaller builds an Installer over the home tier's Remote server root and the image-shipped
// vsix, wired to the given subprocess runner and the shipped poll cadence.
func NewInstaller(cfg *config.Config, runner wexec.Runner) *Installer {
	path, present := VsixPath()
	return &Installer{root: cfg.VscodeRemoteDir(), vsix: path, present: present, run: runner, interval: InstallInterval}
}

// Run gives the pod its one attempt at the extension: it polls the home tier until a real server tree
// exists, installs the shipped vsix through the newest of them, and returns — success or not. A
// failed install is not retried within the pod; an environment restart is the way to retry it.
func (i *Installer) Run(ctx context.Context) {
	if !i.present {
		slog.Warn("no extension vsix found; Remote-SSH windows get no session-restore extension — run scripts/package-extension.sh")
		return
	}
	ticker := time.NewTicker(i.interval)
	defer ticker.Stop()
	for {
		if server := i.pick(); server != "" {
			i.install(server)
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// install runs the one `--force` install, through the server the pick chose.
func (i *Installer) install(server string) {
	slog.Info("installing the extension into a VS Code server", "server", server)
	if _, err := i.run.Run(wexec.Spec{Args: []string{server, "--install-extension", i.vsix, "--force"}}); err != nil {
		slog.Error("failed to install the extension", "server", server, "error", err)
	}
}

// pick chooses the server the pod's attempt goes through: the newest by the CLI's own recency index,
// falling back to glob order when that index names none of them. It returns "" while the home tier
// holds no installable server — every env until a client connects, and an env whose only trees are
// still downloading — which is what keeps Run waiting.
func (i *Installer) pick() string {
	found := i.servers()
	if len(found) == 0 {
		return ""
	}
	for _, name := range i.recency() {
		for _, server := range found {
			if server.name == name {
				return server.bin
			}
		}
	}
	return found[0].bin
}

// server is one installable VS Code Remote server: the `code-server` entry point an install runs, and
// the tree's own directory name — the string lru.json orders.
type server struct {
	name string
	bin  string
}

// servers returns every installable Remote server under the home tier in glob order, skipping the
// trees the CLI is still unpacking. Glob's only error is ErrBadPattern and these patterns are
// constants, so a missing root is simply no match.
func (i *Installer) servers() []server {
	var found []server
	for _, layout := range serverLayouts {
		matches, _ := filepath.Glob(filepath.Join(i.root, layout.glob))
		for _, bin := range matches {
			dir := bin
			for n := 0; n < layout.depth; n++ {
				dir = filepath.Dir(dir)
			}
			name := filepath.Base(dir)
			if _, staging := stagedTree(name); staging {
				continue
			}
			found = append(found, server{name: name, bin: bin})
		}
	}
	return found
}

// recency reads the CLI's lru.json, most-recent-first. Absent, unreadable or unparseable it yields no
// order at all rather than costing the pod its attempt: the file is an undocumented VS Code internal
// that can change shape without notice, and the legacy bin/<commit>/ layout never had one.
func (i *Installer) recency() []string {
	raw, err := os.ReadFile(filepath.Join(i.root, lruPath))
	if err != nil {
		return nil
	}
	var names []string
	if err := json.Unmarshal(raw, &names); err != nil {
		return nil
	}
	return names
}
