# Shipping and installing the VS Code extension

The worker ships a VS Code **session-restore** extension and installs it into the per-pod VS Code
server, so that when the operator reconnects to a restarted pod the already-restored Claude sessions
become visible again as terminal panels (D095). This is the worker's side of the feature; the
extension's own source is the
[vscode-extension](../../vscode-extension/docs/index.md) subproject.

## An image file, resolved at runtime — not Go-embedded

The packaged `.vsix` ships as the single file of its **own** `scratch` image
(`vscode-extension/Dockerfile`), carried at that image's root and mounted read-only as a second
ImageVolume — the `share` sibling of the binaries volume ([binary-modes.md](binary-modes.md)), so it
lands at `share/extension.vsix` relative to the worker's own directory. Splitting it out of the
binaries image is what keeps it off the tool sidecars, which mount those binaries but never install
an extension. There is no `//go:embed` of it, no committed sentinel and no runtime write — the only
two embeds in the module are the CLAUDE.md template and the MCP tool definitions.

`internal/vscodeext` resolves it as the **executable's sibling** `../share/extension.vsix`, computed
from `os.Executable()` behind an overridable seam so tests can drive it against a `t.TempDir()`
layout, and reports whether that path stats as a regular file. An `os.Executable()` failure reports
absent rather than crashing.

A composed env pod puts the file there; a dev `go build` does not, so `present` is false there. The tunnel
start path **gates the `--install-extension` argv on that presence** — present installs from the
read-only path, absent omits the flag entirely with a loud warning — so the flag and the file can never
diverge ([capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

## Reopening sessions

The extension reopens one terminal per live session by running the worker's non-interactive
`kc session attach <name>` mode ([sessions/attach.md](sessions/attach.md)). It reopens **panels**; it
does not recreate sessions — the worker's restore-all does that.

## Packaging the .vsix

`scripts/package-extension.sh`, run from `worker/`, packages the extension to the gitignored
`build/extension.vsix`. With no argument it packages the committed version and leaves `package.json`
clean; CI passes a build-numbered version, and the version-only flags apply on that branch alone.

The script is the single source CI invokes and **must** run before the **vsix** image build — that
image, not the worker's, `COPY`s the staged file in, and a build with no prior packaging run
hard-fails at that `COPY`. CI additionally asserts the staged file is non-empty. A dev `go build` or
`go test` needs no vsix. Never commit the staged `.vsix`.
