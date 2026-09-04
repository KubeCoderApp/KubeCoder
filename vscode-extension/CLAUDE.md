# KubeCoder — In-Pod VS Code Session Restore Extension

A small, KubeCoder-owned VS Code **workspace** extension — one of the repo's two VS Code extensions,
and the one that runs inside the env pod. The desktop control surface is `../vscode-desktop/`, a
separate project with the opposite extension kind and no shared code. It makes KubeCoder's state visible in the
VS Code window connected to an env pod — reopening one terminal panel per live session, contributing
two window-title variables (one carrying the environment's identity, one its name alone), surfacing
the environment's warnings with the restart the operator presses to act on them, and putting the
environment's own verbs on F1 (starting a Claude session, stopping the environment, restarting it,
and each `kc project` verb in the primary repo). It reads the worker's
unauthenticated localhost surface (`127.0.0.1:44556`, D071), `/run/kubecoder/env-name` and the
mounted `env.json`, and calls the controller's surface ① for its own environment bearing this pod's
per-env self-action token. It **acts** only on an operator's press; what it does unprompted is
**report** — a heartbeat naming the session panels this window is showing, which is how the worker
tells a live panel from a phantom tmux client
([`docs/viewer-presence.md`](docs/viewer-presence.md)). The remit and its boundary are in
[`docs/conventions.md`](docs/conventions.md).

## Environment

- This subproject lives under `vscode-extension/` in the `/work/KubeCoder` monorepo. The root
  `CLAUDE.md` and root `docs/` apply here.
- It is **not** part of the uv workspace and has no Python. TypeScript on Node 24 / npm 11, against
  the host-provided `vscode` module, compiled by `tsc` under `strict` into `out/` — a tree that
  mirrors the sources, and no bundler ([`docs/compile.md`](docs/compile.md)). Wire boundaries are
  typed from the generated declarations under `contracts/`, never from a hand-written copy
  ([`docs/typing.md`](docs/typing.md)).
- Work scoped to `vscode-extension/`, commit to the single shared repository.

## The one structural rule

**Only `extension.ts` may import `vscode`; everything under `lib/` is `vscode`-free.** That is what
keeps the decision logic testable with no live VS Code host, and it decides where new code goes: if
you reach for `vscode` inside `lib/`, move the host call up and pass plain data down. The module
inventory and the seam pattern for `vscode` *values* are in
[`docs/module-split.md`](docs/module-split.md).

**Zero runtime dependencies.** Only `vscode` is available at runtime; `devDependencies` are exactly
`@vscode/vsce`, `typescript`, `@types/vscode` and `@types/node`. `@types/vscode` is pinned to the
`engines.vscode` floor (`~1.125`), not a floating `^`; when the floor moves, the pin moves with it,
and what bounds where the floor may sit is in [`docs/packaging.md`](docs/packaging.md).
`npm run typecheck` is a **second**, separate `tsc` run: `--noEmit` over the generated wire contracts
in `contracts/` (`contracts/tsconfig.json` names that one file and nothing else), the local half of
the repo's contracts drift gate. The extension's own sources are not its input.

## Docs

This subproject's design lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change
that alters a design or convention is not done until its doc (and, for a decision, the thin `DNNN`
index in `../KubeCoderSpecs/decisions.md`) reflects it.

Before changing how a panel is created or identified, read
[`docs/panel-lifecycle.md`](docs/panel-lifecycle.md): the attach is the pane's own process with no
shell, and the double-open guard keys on an injected env value rather than the tab title. Both are
load-bearing and easy to undo by accident.

The worker owns the other half of this feature — packaging, delivery into the pod, resolution,
install, and the `kc session attach` subcommand itself. Link to
[`../worker/docs/vscode-extension.md`](../worker/docs/vscode-extension.md); do not restate it.

One command here is contributed for a caller outside this project: `kubecoder.openSessionPanel`,
which the desktop extension invokes across the window's two extension hosts
([`docs/panel-lifecycle.md`](docs/panel-lifecycle.md)). Renaming it breaks that call, and the
desktop project's manifest test is what reds.

## Testing

Every `lib/` module carries full unit coverage, and `extension.ts`'s wiring is driven under the
fake-host harness in `test/support/`; a change without a test is incomplete.

```bash
npm install                 # tsc, and the rest of the devDependencies
npm test                    # compile, then node --test over out/test/*.test.js
python3 tools/run_tests.py  # the same, as a pass/fail gate
```

Both need the install — `tsc` comes out of `node_modules`, which is what this component's
`setup: cexec frontend npm install --no-audit` is for. Host-bound behaviour (real
terminal creation, focus over the tunnel, the workbench accepting the title-variable command,
per-window env isolation) **cannot** be validated here: see
[`docs/live-verification.md`](docs/live-verification.md) and do not claim it as sandbox-verified.
