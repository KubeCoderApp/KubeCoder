# Packaging & provisioning

How this subproject becomes a `.vsix` and how that artifact reaches a running env pod. The
build is owned here; the embed/install and the `kc session attach` subcommand are owned by the
**worker** — this doc records the extension's side of that contract and points at the worker
for the rest.

## Building the .vsix

```bash
npm run package   # vsce package -> kubecoder-session-restore-<version>.vsix
```

The packaging rules that keep the artifact small and predictable:

- **Zero runtime dependencies** — only the host-provided `vscode` module is available at
  runtime; do not add one.
- **`devDependencies` are exactly** `@vscode/vsce` (packaging) and `@types/vscode` (editor
  types). `@types/vscode` is pinned to the `engines.vscode` floor (`~1.93`), **not** a floating
  `^` that would resolve up to the deployed server version. No gate reads it — nothing in this
  subproject typechecks — so the pin's effect is on what an **editor's** language service
  resolves. **When the floor moves, the pin moves with it.** The floor is `^1.93.0` because the
  `registerWindowTitleVariable` workbench command the extension calls first shipped in VS Code
  1.93.0 (D175).
- `package.json` + `package-lock.json` are committed so CI can `npm ci`; `.vscodeignore`
  excludes `test/`, `docs/`, and `CLAUDE.md` from the package.

A built `.vsix` is committed at the subproject root. The worker build regenerates it on its own
during the image build, so treat the committed copy as a convenience artifact, not the source
of truth — the source is this subproject.

## The provisioning contract (worker-owned)

The artifact plugs into a worker-side chain; the worker is the owner of each step, documented
in the worker docs:

1. The worker **Go-embeds** the `.vsix` and builds it at image time
   (`scripts/package-extension.sh`).
2. On every `code tunnel` start the worker installs it via `code tunnel --install-extension`,
   gated on the actual write (D095). VS Code's extension scanner is authoritative, so the
   install is correct-by-construction and idempotent/version-keyed.
3. The panels the extension opens **are** a `kc session attach <name>` process — the worker's
   non-interactive attach subcommand (exit codes 1/2/3, poll-then-attach, never creates a
   session), launched as the terminal's own process with no shell in between.

Do not re-document the worker internals here; when the embed or attach behaviour changes, the
owning doc is in `worker/docs/`.
