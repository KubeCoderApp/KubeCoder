# The embedded VS Code extension

The worker ships a VS Code **session-restore** extension and installs it into the per-pod VS Code
server, so that when the operator reconnects to a restarted pod the already-restored Claude sessions
(see [sessions/registry-and-tmux.md](sessions/registry-and-tmux.md)) become visible again as terminal
panels (D095). This is the worker's side of the feature; the extension's own source lives in the
[vscode-extension](../../vscode-extension/docs/index.md) subproject.

## Image file → resolve → install (D121)

The packaged `.vsix` ships as a plain file in the worker's read-only ImageVolume (`scratch` image
laid out `bin/worker` + `share/extension.vsix`, mounted at `/opt/kubecoder`) — **not** Go-embedded.
`internal/vscodeext` resolves it relative to the worker executable so `code tunnel
--install-extension` can load it:

- The `.vsix` is produced by `scripts/package-extension.sh` and staged at the gitignored
  `build/extension.vsix`, which the scratch `Dockerfile` `COPY`s into the image at
  `share/extension.vsix`. No `//go:embed`, no committed sentinel, no runtime write.
- `VsixPath()` computes the path as the executable's sibling `../share/extension.vsix` (via
  `os.Executable()` behind an overridable seam, so tests drive it against a `t.TempDir()` layout)
  and reports whether that read-only file is present. A shipped image carries it; a dev `go build`
  does not, so `present` is `false` (and the caller logs a loud `slog.Warn`).
- The tunnel start path gates the `--install-extension` argv on that file existence — present →
  install with the read-only path; absent → omit the flag — so the flag and the file can never
  diverge (see [capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

## Reopening sessions

The extension reopens one terminal per live session by running the worker's non-interactive
`worker session attach <name>` mode (see [sessions/attach.md](sessions/attach.md)); it reopens panels, it does
not recreate sessions (the worker's restore-all does that). Installing a programmatic extension into
KubeCoder-owned server infrastructure is consistent with the no-tasks-file rule (D073), not a reversal
of it — it touches no operator tree.
