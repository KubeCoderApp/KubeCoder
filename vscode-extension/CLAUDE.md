# KubeCoder — VS Code Session Restore Extension

This subproject is a small, KubeCoder-owned VS Code **workspace** extension. It makes the env
pod's state visible in the VS Code window that is connected to it, in two ways:

- **Session panels.** On startup it reopens **one terminal panel per live Claude/tmux session**
  and re-attaches it via `kc session attach <name>`, closing the gap where a restarted pod's
  already-revived sessions (`RestoreAll`, D069) are invisible in the reconnecting window. It
  does **not** recreate sessions — it only reopens panels and re-attaches.
- **Window title.** It contributes one window-title variable, `${kubecoderRootName}`, carrying
  the environment's identity (D175). The operator writes the `window.title` template; the
  extension writes no VS Code settings.

It is a read-only client of the worker's existing unauthenticated localhost surface
`GET http://127.0.0.1:44556/local/sessions` (D071) and of the per-pod env-name file. There is
**no** wire-contract change.

## Toolchain

- Plain **CommonJS JavaScript** against the host-provided `vscode` module — no transpile or
  bundle step beyond packaging. Node 24 / npm 11.
- **Zero runtime dependencies.** Only `vscode` is available at runtime. `devDependencies`
  are exactly `@vscode/vsce` (packaging) and `@types/vscode` (editor types, pinned to the
  `engines.vscode` floor `~1.93`, NOT a floating `^`). When the floor moves, the pin moves
  with it.
- `package.json` + `package-lock.json` are committed so CI can `npm ci`.

## Module layout

The decision logic is factored into `vscode`-free modules so it is unit-testable with no
live VS Code host:

- `lib/plan.js` — **pure**, `vscode`-free decision logic (`planRestore`, `planOpen`,
  `acceptsSignal`). No imports.
- `lib/sessions.js` — **`vscode`-free** quiet-failure HTTP read over Node's `http`.
- `lib/events.js` — **`vscode`-free** long-lived open-session SSE consumer over Node's `http`.
- `lib/window.js` — **`vscode`-free** per-window identity: mints this window's opaque token and
  builds the SSE subscribe path that declares it.
- `lib/title.js` — **pure**, `vscode`-free composition of the `${kubecoderRootName}` value. No
  imports.
- `lib/envname.js` — **`vscode`-free** read + directory watch of the per-pod env-name file over
  Node's `fs`.
- `extension.js` — the thin `vscode`-aware wiring (`activate`/`deactivate`, the command, the
  create/send/show loop, the window-id injection, the title-variable registration). The only
  module that imports `vscode`.

See [`docs/code-style.md`](docs/code-style.md) for the layout/style rules and
[`docs/index.md`](docs/index.md) for the full doc index.

## Testing

```bash
npm test     # node --test over test/*.test.js
```

Every `lib/` module is fully covered. The VS Code-host-bound behaviour (real terminal
creation, the sparkle icon, focus over the tunnel, and the workbench actually accepting the
title-variable command) is **live-verification only** (LV-03) and is not automated; so is the
premise that a window's injected `KUBECODER_VSCODE_WINDOW_ID` reaches only its own terminals
(LV-01). See [`docs/testing.md`](docs/testing.md).

## Packaging + provisioning

```bash
npm run package   # vsce package -> kubecoder-session-restore-<version>.vsix
```

The build packages this subproject into a `.vsix`; the worker ships it as a plain file in its
image and installs it on every `code tunnel` start via `--install-extension` (D121 — see
[`../worker/docs/vscode-extension.md`](../worker/docs/vscode-extension.md)). The CI packaging
step, the worker wiring, and the `kc session attach` subcommand are **out of scope for this
subproject** — see slice 034.

## Documentation

This subproject sits in the `/work/KubeCoder` monorepo: the root `CLAUDE.md` and root
[`docs/`](../docs/index.md) apply here. Its own design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until
its doc (and, for a decision, the thin `DNNN` index) reflects it.

## Specs

Requirements and rationale live in the sibling specs repo `../KubeCoderSpecs`:
- Slice: `slices/034_vscode_session_restore_extension/`
- Design doc: `handovers/design_session_terminal_restore_extension.md`
