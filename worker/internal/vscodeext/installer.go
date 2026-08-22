package vscodeext

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

// InstallInterval is how often the installer rescans the Remote server tree. A server appears when
// the operator connects, and the window it belongs to picks the extension up on its next reload, so
// the interval only decides how long that first reload has to wait.
const InstallInterval = 30 * time.Second

// stampFile records, inside a server's own directory, the digest of the vsix last installed into it.
// Keeping it there rather than in a side index is what makes a removed server forget: the stamp goes
// with the tree it describes, so a reinstalled server is a new server.
const stampFile = ".kubecoder-extension"

// serverGlobs match the `code-server` entry point of the two VS Code Remote server layouts, relative
// to ~/.vscode-server: the CLI-managed one a current client installs
// (cli/servers/<quality>-<commit>/server/) and the legacy per-commit one (bin/<commit>/). The tunnel's
// own server tree is NOT under this root — it lives in the per-pod CLI data dir — so these patterns
// select exactly the servers no `code tunnel --install-extension` ever reaches.
var serverGlobs = []string{
	filepath.Join("cli", "servers", "*", "server", "bin", "code-server"),
	filepath.Join("bin", "*", "bin", "code-server"),
}

// Installer keeps the shipped extension present in every VS Code Remote server on the home tier.
// Remote-SSH has no install hook of the tunnel's kind — the client downloads its own server into
// ~/.vscode-server and `remote.SSH.defaultExtensions` takes marketplace ids only — so the worker
// polls for a server that has newly appeared and runs its `code-server --install-extension` itself.
// The operator installs nothing.
type Installer struct {
	root string
	vsix string
	// present is the resolved vsix's existence: a composed env pod carries the file, a dev `go build`
	// does not, and an absent vsix makes Run a no-op rather than an install of nothing.
	present bool
	run     wexec.Runner
}

// NewInstaller builds an Installer over the home tier's Remote server root and the image-shipped
// vsix, wired to the given subprocess runner.
func NewInstaller(cfg *config.Config, runner wexec.Runner) *Installer {
	path, present := VsixPath()
	return &Installer{root: cfg.VscodeRemoteDir(), vsix: path, present: present, run: runner}
}

// Run installs the extension into every Remote server for the pod's life: once immediately, so a pod
// that comes back to an existing server does not wait out an interval, and then on every tick until
// ctx is cancelled.
func (i *Installer) Run(ctx context.Context) {
	if !i.present {
		slog.Warn("no extension vsix found; Remote-SSH windows get no session-restore extension — run scripts/package-extension.sh")
		return
	}
	i.installAll()
	ticker := time.NewTicker(InstallInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			i.installAll()
		}
	}
}

// installAll is one pass over the server tree. The vsix digest is read per pass rather than cached,
// so the pass costs nothing at all when there is no server to install into.
func (i *Installer) installAll() {
	servers := i.servers()
	if len(servers) == 0 {
		return
	}
	digest, err := fileDigest(i.vsix)
	if err != nil {
		slog.Error("failed to read the extension vsix", "path", i.vsix, "error", err)
		return
	}
	for _, server := range servers {
		i.install(server, digest)
	}
}

// servers returns the `code-server` entry point of every Remote server under the home tier. Glob's
// only error is ErrBadPattern and these patterns are constants, so a missing root is simply no match.
func (i *Installer) servers() []string {
	var found []string
	for _, glob := range serverGlobs {
		matches, _ := filepath.Glob(filepath.Join(i.root, glob))
		found = append(found, matches...)
	}
	return found
}

// install brings one server onto this vsix unless its stamp already names it — a new server installs
// once, a deploy shipping a different vsix installs again, and every other pass costs one file read.
// A failed install leaves no stamp, so the next pass retries it; a server whose tree is still being
// unpacked is exactly that case.
func (i *Installer) install(server, digest string) {
	// <server-root>/bin/code-server -> <server-root>, in both layouts.
	root := filepath.Dir(filepath.Dir(server))
	stamp := filepath.Join(root, stampFile)
	if recorded, err := os.ReadFile(stamp); err == nil && string(recorded) == digest {
		return
	}
	slog.Info("installing the extension into a VS Code server", "server", root)
	if _, err := i.run.Run(wexec.Spec{Args: []string{server, "--install-extension", i.vsix, "--force"}}); err != nil {
		slog.Error("failed to install the extension", "server", root, "error", err)
		return
	}
	if err := os.WriteFile(stamp, []byte(digest), 0o644); err != nil {
		slog.Error("failed to record the installed extension", "path", stamp, "error", err)
	}
}

// fileDigest is the "which vsix is this" signal. The version inside the package is unreadable from
// here — the resolver yields a path and a presence bool, and the version is baked in at package time
// by scripts/package-extension.sh — so the file's own content stands in for it.
func fileDigest(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
