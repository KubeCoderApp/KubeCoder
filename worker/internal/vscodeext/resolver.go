// Package vscodeext resolves the packaged VS Code session-restore extension (slice 034) that the
// worker installs into the per-pod VS Code server, and installs it into the servers a Remote-SSH
// client brings up for itself. Over the tunnel the install rides `code tunnel --install-extension`;
// over SSH there is no such hook, so Installer waits for a server to appear on the home tier and runs
// its `code-server --install-extension` once per pod (slice 170). PruneStores keeps the env's two VS
// Code server stores down to the servers it last ran, once per pod start (slice 235). The `.vsix`
// is shipped as a plain file in its own read-only ImageVolume (D121), a sibling of the binaries
// one: the controller mounts the worker image at /opt/kubecoder/bin and the vsix image at
// /opt/kubecoder/share, so the running daemon finds the extension as the sibling
// ../share/extension.vsix of its own executable — nothing hardcodes the mount path.
//
// VsixPath computes that sibling from os.Executable() (behind an overridable seam) and reports whether
// the file is actually present. The caller gates the install argv on that presence: a real image
// carries the vsix; a dev `go build` does not, so present is false and the install flag is omitted.
// There is no runtime write — the vsix is read directly from the read-only image.
package vscodeext

import (
	"os"
	"path/filepath"
)

// executable is the os.Executable seam (overridable in tests) used to locate the worker binary, off
// which the sibling ../share/extension.vsix is resolved. It is the only seam in this package.
var executable = os.Executable

// VsixPath resolves the packaged extension vsix as the ../share/extension.vsix sibling of the worker
// executable and reports whether it is present as a regular file. The path is computed via
// filepath.Join (so the `..` is cleaned/canonical) from filepath.Dir(executable()). On an
// os.Executable() error it returns ("", false) — skip, never crash. present is true only when the
// computed path exists as a regular (non-directory) file; otherwise the caller omits the
// --install-extension flag.
func VsixPath() (path string, present bool) {
	exe, err := executable()
	if err != nil {
		return "", false
	}
	path = filepath.Join(filepath.Dir(exe), "..", "share", "extension.vsix")
	info, err := os.Stat(path)
	present = err == nil && info.Mode().IsRegular()
	return path, present
}
