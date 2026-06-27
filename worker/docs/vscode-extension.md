# The embedded VS Code extension

The worker ships a VS Code **session-restore** extension and installs it into the per-pod VS Code
server, so that when the operator reconnects to a restarted pod the already-restored Claude sessions
(see [sessions/registry-and-tmux.md](sessions/registry-and-tmux.md)) become visible again as terminal
panels (D095). This is the worker's side of the feature; the extension's own source lives in the
[vscode-extension](../../vscode-extension/docs/index.md) subproject.

## Embed → materialise → install

`internal/vscodeext` Go-embeds the packaged `.vsix` as a build-time asset and materialises it to a
stable on-disk path so `code tunnel --install-extension` can load it:

- The `.vsix` is produced by `scripts/package-extension.sh` and dropped at the embed path
  (`embed/extension.vsix`, gitignored). A committed `embed/.gitkeep` sentinel keeps the
  `//go:embed all:embed` directive matching on a fresh checkout, so the module compiles without
  packaging — the same embed-asset convention as the CLAUDE.md template (D054).
- `Materialize()` writes the embedded vsix to `VsixPath` (`/opt/kubecoder-worker/extension.vsix`, on
  the per-pod writable volume beside the worker binary). It returns `ok=true` **only when a real vsix
  was actually written** — when only the sentinel is embedded it writes nothing and returns `false`
  with a loud `slog.Warn`.
- The tunnel start path gates the `--install-extension` argv on that write result, not on a
  compile-time presence check, so the flag and the file can never diverge (see
  [capabilities/code-tunnel.md](capabilities/code-tunnel.md)).

## Reopening sessions

The extension reopens one terminal per live session by running the worker's non-interactive
`worker session attach <name>` mode (see [sessions/attach.md](sessions/attach.md)); it reopens panels, it does
not recreate sessions (the worker's restore-all does that). Installing a programmatic extension into
KubeCoder-owned server infrastructure is consistent with the no-tasks-file rule (D073), not a reversal
of it — it touches no operator tree.
