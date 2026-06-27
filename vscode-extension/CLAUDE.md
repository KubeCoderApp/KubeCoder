# KubeCoder — VS Code Session Restore Extension

This subproject is a small, KubeCoder-owned VS Code **workspace** extension. On VS Code
startup inside the env pod it reopens **one terminal panel per live Claude/tmux session**
and re-attaches it via `worker session attach <name>`, closing the UI-only gap where a restarted
pod's already-revived sessions (`RestoreAll`, D069) are invisible in the reconnecting VS
Code window. It does **not** recreate sessions — it only reopens panels and re-attaches.

It is a new read-only client of the worker's existing unauthenticated localhost surface
`GET http://127.0.0.1:44556/local/sessions` (D071). There is **no** wire-contract change.

## Toolchain

- Plain **CommonJS JavaScript** against the host-provided `vscode` module — no transpile or
  bundle step beyond packaging. Node 24 / npm 11.
- **Zero runtime dependencies.** Only `vscode` is available at runtime. `devDependencies`
  are exactly `@vscode/vsce` (packaging) and `@types/vscode` (editor types, pinned to the
  `engines.vscode` floor `~1.75`, NOT a floating `^`).
- `package.json` + `package-lock.json` are committed so CI can `npm ci`.

## Module layout

The decision logic is factored into `vscode`-free modules so it is unit-testable with no
live VS Code host:

- `lib/plan.js` — **pure**, `vscode`-free decision logic (`planRestore`). No imports.
- `lib/sessions.js` — **`vscode`-free** quiet-failure HTTP read over Node's `http`.
- `extension.js` — the thin `vscode`-aware wiring (`activate`/`deactivate`, the command, the
  create/send/show loop). The only module that imports `vscode`.

See [`docs/code-style.md`](docs/code-style.md) for the layout/style rules and
[`docs/index.md`](docs/index.md) for the full doc index.

## Testing

```bash
npm test     # node --test over test/*.test.js
```

`lib/plan.js` and `lib/sessions.js` are fully covered. The VS Code-host-bound behaviour
(real terminal creation, the sparkle icon, focus over the tunnel) is **live-verification
only** (LV-03) and is not automated. See [`docs/testing.md`](docs/testing.md).

## Packaging + provisioning

```bash
npm run package   # vsce package -> kubecoder-session-restore-<version>.vsix
```

The build packages this subproject into a `.vsix`; the worker embeds that artifact (Go
embed) and installs it on every `code tunnel` start via `--install-extension`. The CI
packaging step, the worker Go-embed wiring, and the `worker session attach` subcommand are **out of
scope for this subproject** — see slice 034.

## Documentation

This subproject's design + conventions live in **`docs/`** as small, single-topic docs indexed by
**`docs/index.md`** — the entry point a plan's required-reading list is built from, so keep each doc
small and its index line precise. Cross-cutting and system-level design lives in the **root**
[`docs/`](../docs/index.md), and the [documentation model](../docs/documentation-model.md) is how the
whole set is organized and kept current. A change that alters the design or a convention here is not
done until its doc — and, for a decision, the thin `DNNN` index — reflects it.

## Design philosophy

Clean breaking changes, no tombstones, testability is critical — the root
`/work/KubeCoder/CLAUDE.md` rules apply here too.

## Specs

Requirements and rationale live in the sibling specs repo `../KubeCoderSpecs`:
- Slice: `slices/034_vscode_session_restore_extension/`
- Design doc: `handovers/design_session_terminal_restore_extension.md`
