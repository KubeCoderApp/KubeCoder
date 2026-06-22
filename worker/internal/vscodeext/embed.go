// Package vscodeext carries the packaged VS Code session-restore extension (slice 034) as a
// Go-embedded build-time asset and materialises it to a stable on-disk path so `code tunnel
// --install-extension` can load it into the per-pod VS Code server. The `.vsix` is produced by
// scripts/package-extension.sh and dropped at embed/extension.vsix (gitignored); a committed
// embed/.gitkeep sentinel keeps the `//go:embed all:embed` directive matching on a fresh
// checkout so the module compiles without packaging (D054 — the same `//go:embed` asset
// convention as internal/claudemd).
//
// Materialize writes the embedded vsix to disk, reporting (via its ok return) whether a real vsix
// was actually written; when only the sentinel is embedded (a dev build with no real vsix) it
// writes nothing and reports absent so the caller omits the install flag rather than passing a
// missing path. The argv is gated on that write result — not on a separate compile-time presence
// check — so the flag and the file can never diverge.
package vscodeext

import (
	"embed"
	"io/fs"
	"os"
	"path/filepath"
)

// VsixPath is the single shared on-disk path the worker materialises the embedded vsix to and
// the `code tunnel --install-extension` argv references. It lives under the per-pod writable
// `worker-app` emptyDir (the worker binary itself runs from /opt/kubecoder-worker/worker), so a
// per-pod write here is valid and never crosses the shared home.
const VsixPath = "/opt/kubecoder-worker/extension.vsix"

// vsixName is the embedded vsix filename (under the embed root) the real packaged artifact lands
// at; embed/.gitkeep is the sentinel that keeps the directory embed matching when it is absent.
const vsixName = "extension.vsix"

//go:embed all:embed
var embedded embed.FS

// Materialize writes the embedded vsix to VsixPath, returning ok=true on a successful write. When
// only the sentinel is embedded (no real vsix) it returns ok=false with no write and no error, so
// the caller skips the install flag. Any error is a genuine write failure (a read-only target),
// surfaced to the caller. The fs.FS source + target path are parameters so a unit test can inject
// NON-EMPTY bytes and a t.TempDir() target without a committed binary.
func Materialize() (ok bool, err error) {
	return materialize(embedded, VsixPath)
}

// materialize is the seam Materialize wraps: it reads the vsix from src and writes it to target.
// Absent vsix → (false, nil); present → write then (true, nil); a write error → (false, err).
func materialize(src fs.FS, target string) (bool, error) {
	data, err := fs.ReadFile(src, filepath.Join("embed", vsixName))
	if err != nil {
		// Only the sentinel is embedded — no real vsix to install.
		return false, nil
	}
	// In production the parent (/opt/kubecoder-worker) always pre-exists — the worker binary runs
	// from it — so this MkdirAll is a no-op there. It is kept deliberately: cheap, idempotent, and
	// it guards a future change to VsixPath (or a non-default target) without a separate code path.
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return false, err
	}
	if err := os.WriteFile(target, data, 0o644); err != nil {
		return false, err
	}
	return true, nil
}
