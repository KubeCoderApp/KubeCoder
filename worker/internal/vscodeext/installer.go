package vscodeext

import (
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
)

// InstallInterval is how often the installer rescans the env for the server tree it installs
// through. A server appears when the operator connects or first opens the editor, so the interval
// only decides how long the pod's first window waits for its extension.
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

// serverLayout matches one layout's `code-server` entry point, relative to its root. depth is how
// many directories up from the entry point the tree's own directory sits — the name the root's
// lru.json orders and stagedTree tests.
type serverLayout struct {
	glob  string
	depth int
}

// remoteLayouts match the `code-server` entry point of the two VS Code Remote server layouts,
// relative to ~/.vscode-server: the CLI-managed one a current client installs
// (cli/servers/<quality>-<commit>/server/) and the legacy per-commit one (bin/<commit>/). The tunnel's
// own server tree is NOT under this root — it lives in the per-pod CLI data dir — so these patterns
// select exactly the servers no `code tunnel --install-extension` ever reaches.
var remoteLayouts = []serverLayout{
	{filepath.Join("cli", "servers", "*", "server", "bin", "code-server"), 3},
	{filepath.Join("bin", "*", "bin", "code-server"), 2},
}

// releaseLayouts match the `code-server` entry point of an editor release, relative to the CLI data
// dir's serve-web/ folder: serve-web/<commit>/bin/code-server.
var releaseLayouts = []serverLayout{
	{filepath.Join("*", "bin", "code-server"), 2},
}

// serverRoot is one folder the installer looks for servers under: its layouts, and its lru.json
// relative to it.
type serverRoot struct {
	dir     string
	layouts []serverLayout
	lru     string
}

// Installer puts the shipped extension into the home tier's VS Code Remote server extensions dir,
// once per pod. Neither Remote-SSH nor the editor has an install hook of the tunnel's kind — a
// Remote-SSH client downloads its own server into ~/.vscode-server, the editor downloads its release
// into the CLI data dir's serve-web/ on its first open, and `remote.SSH.defaultExtensions` takes
// marketplace ids only — so the worker waits for a server of either to appear and runs its
// `code-server --install-extension` itself. The operator installs nothing.
//
// One install serves the whole home: `--install-extension` unpacks into the shared per-home
// ~/.vscode-server/extensions/ directory, which every server under that home reads — the editor's
// releases included, whose server keeps its data in ~/.vscode-server too — and so does one a later
// VS Code update brings down. So there is nothing to repeat, and no state is kept across pods: an
// extension removed on the VS Code side comes back with an environment restart.
type Installer struct {
	roots []serverRoot
	vsix  string
	// present is the resolved vsix's existence: a composed env pod carries the file, a dev `go build`
	// does not, and an absent vsix makes Run a no-op rather than an install of nothing.
	present  bool
	run      wexec.Runner
	interval time.Duration
}

// NewInstaller builds an Installer over the home tier's Remote server root, the editor's release
// folder where the CLI data dir is set, and the image-shipped vsix, wired to the given subprocess
// runner and the shipped poll cadence.
func NewInstaller(cfg *config.Config, runner wexec.Runner) *Installer {
	roots := []serverRoot{{dir: cfg.VscodeRemoteDir(), layouts: remoteLayouts, lru: lruPath}}
	if releases := cfg.ServeWebDir(); releases != "" {
		roots = append(roots, serverRoot{dir: releases, layouts: releaseLayouts, lru: "lru.json"})
	}
	path, present := VsixPath()
	return &Installer{roots: roots, vsix: path, present: present, run: runner, interval: InstallInterval}
}

// Run gives the pod its one attempt at the extension: it polls the roots until a real server tree
// exists, installs the shipped vsix through the one pick chooses, and returns — success or not.
// A failed install is not retried within the pod; an environment restart is the way to retry it.
func (i *Installer) Run(ctx context.Context) {
	if !i.present {
		slog.Warn("no extension vsix found; Remote-SSH and editor windows get no session-restore extension — run scripts/package-extension.sh")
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

// pick chooses the server the pod's attempt goes through: in the first root that holds one, the
// newest by that root's own recency index, falling back to glob order when that index names none of
// them. It returns "" while no root holds an installable server — every env until a client connects
// or the editor is first opened, and an env whose only trees are still downloading — which is what
// keeps Run waiting.
func (i *Installer) pick() string {
	for _, root := range i.roots {
		if server := root.pick(); server != "" {
			return server
		}
	}
	return ""
}

// pick chooses the root's newest installable server by its recency index, else the first in glob
// order; "" when it holds none.
func (r serverRoot) pick() string {
	found := r.servers()
	if len(found) == 0 {
		return ""
	}
	for _, name := range r.recency() {
		for _, server := range found {
			if server.name == name {
				return server.bin
			}
		}
	}
	return found[0].bin
}

// server is one installable VS Code server: the `code-server` entry point an install runs, and the
// tree's own directory name — the string its root's lru.json orders.
type server struct {
	name string
	bin  string
}

// servers returns every installable server under the root in glob order, skipping the trees the CLI
// is still unpacking. Glob's only error is ErrBadPattern and these patterns are constants, so a
// missing root is simply no match.
func (r serverRoot) servers() []server {
	var found []server
	for _, layout := range r.layouts {
		matches, _ := filepath.Glob(filepath.Join(r.dir, layout.glob))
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

// recency reads the root's lru.json, most-recent-first. Absent, unreadable or unparseable it yields
// no order at all rather than costing the pod its attempt: the file is an undocumented VS Code
// internal that can change shape without notice, and the legacy bin/<commit>/ layout never had one.
func (r serverRoot) recency() []string {
	raw, err := os.ReadFile(filepath.Join(r.dir, r.lru))
	if err != nil {
		return nil
	}
	var names []string
	if err := json.Unmarshal(raw, &names); err != nil {
		return nil
	}
	return names
}
