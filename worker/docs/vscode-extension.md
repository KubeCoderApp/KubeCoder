# Shipping and installing the VS Code extension

The worker ships a VS Code **session-restore** extension and installs it into the per-pod VS Code
server, so that when the operator reconnects to a restarted pod the already-restored Claude sessions
become visible again as terminal panels (D095). This is the worker's side of the feature; the
extension's own source is the
[vscode-extension](../../vscode-extension/docs/index.md) subproject.

## An image file, resolved at runtime — not Go-embedded

The packaged `.vsix` ships as a plain file in the worker's read-only ImageVolume, at
`share/extension.vsix` beside `bin/` ([binary-modes.md](binary-modes.md)). There is no `//go:embed` of
it, no committed sentinel and no runtime write — the only two embeds in the module are the CLAUDE.md
template and the MCP tool definitions.

`internal/vscodeext` resolves it as the **executable's sibling** `../share/extension.vsix`, computed
from `os.Executable()` behind an overridable seam so tests can drive it against a `t.TempDir()`
layout, and reports whether that path stats as a regular file. An `os.Executable()` failure reports
absent rather than crashing.

A shipped image carries the file; a dev `go build` does not, so `present` is false there. The tunnel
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

The script is the single source CI invokes and **must** run before the image build — a build with no
prior packaging run hard-fails at the Dockerfile `COPY`, and CI additionally asserts the staged file is
non-empty. A dev `go build` or `go test` needs no vsix. Never commit the staged `.vsix`.
