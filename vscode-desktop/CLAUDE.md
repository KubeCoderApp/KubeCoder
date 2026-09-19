# KubeCoder — Desktop VS Code Extension

A KubeCoder-owned VS Code **UI** extension, running on the operator's own machine. It is the
desktop control surface for the whole environment fleet: its own Activity Bar container holding an
environment tree, a timers view and a capacity panel, live off the controller's fleet stream for as
long as the window is open, with the fleet's verbs on the rows — start, stop, kill, retry, restart,
reset, delete, rename, create, sessions, the Samba folder, and one open pair per configured
transport; run now and delete on a timer — plus a help verb in the view title that opens the manual
on the controller's own origin. It works in a plain local window attached to nothing, which is the
whole point.

It is a **second, separate extension** from `vscode-extension/`, not a mode of it: that one is a
`workspace` extension carrying one environment's state into the window attached to it, off
pod-localhost surfaces that do not exist here. No code is shared. The one thing that crosses is a
command — the session attach invokes `kubecoder.openSessionPanel`, which the in-pod extension
contributes and VS Code routes across the window's two extension hosts
([`docs/sessions.md`](docs/sessions.md)).

The remit and its boundaries are in [`docs/conventions.md`](docs/conventions.md).

## Environment

- This subproject lives under `vscode-desktop/` in the `/work/KubeCoder` monorepo. The root
  `CLAUDE.md` and root `docs/` apply here.
- It is **not** part of the uv workspace, has no Python, and is in no npm workspace either — its
  own lockfile, its own `node_modules`, shared with nothing. TypeScript against the host-provided
  `vscode` module, compiled by `tsc` under `strict` into `out/`, a tree that mirrors the sources,
  and no bundler.
- Wire boundaries are typed from the generated declarations under `contracts/`, never from a
  hand-written copy. That file is byte-identical to the one `vscode-extension/` carries — one
  projection, two consumers
  ([`typescript-codegen.md`](../packages/kubecoder-contracts/docs/typescript-codegen.md)).
- Work scoped to `vscode-desktop/`, commit to the single shared repository.

## The one structural rule

**Only `extension.ts` imports `vscode` as a value; everything under `lib/` is `vscode`-free.** That
is what keeps the decision logic testable with no live VS Code host, and it decides where new code
goes: if you reach for `vscode` inside `lib/`, move the host call up and pass plain data down. The
one admitted exception is a **type-only** import, which erases.

**Zero runtime dependencies.** Only `vscode` and Node's built-ins are available at runtime;
`devDependencies` are exactly `typescript`, `@types/vscode`, `@types/node` and `@vscode/vsce`.
`@types/vscode` is pinned to the `engines.vscode` floor (`~1.125`), not a floating `^`, so the
compiler refuses an API the floor does not guarantee; when the floor moves, the pin moves with it.

**Nothing in `lib/` throws or logs.** Every call resolves to a named outcome, and what reaches the
operator is decided in `extension.ts` by one rule: a failure behind a press is reported, a failure
behind something the extension did on its own is not.

## Docs

This subproject's design lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change
that alters a design or convention is not done until its doc (and, for a decision, the thin `DNNN`
index in `../KubeCoderSpecs/decisions.md`) reflects it.

Two docs are worth reading before touching what they cover, because both are easy to undo by
accident. [`docs/row-actions.md`](docs/row-actions.md): a row's buttons are decided by tokens in its
`contextValue` matched against `when` clauses built from the same names, and the manifest test runs
the host's own match rather than comparing the two sides — a verb you add is covered by extending
its button table. [`docs/environment-rows.md`](docs/environment-rows.md): no hover here may be
flagged `supportThemeIcons` while wire text shares the string, and no hover may carry a `$(…)`
glyph of its own.

The operator-facing half — installing this extension and what it shows — is the manual's
[`using/vscode-desktop.md`](../manual/docs/using/vscode-desktop.md).

## Testing

Every `lib/` module carries full unit coverage, and `extension.ts`'s wiring is driven under the
fake-host harness in `test/support/` against a real loopback HTTP server; a change without a test is
incomplete.

```bash
npm install                 # tsc, and the rest of the devDependencies
npm test                    # compile, then node --test over out/test/*.test.js
npm run typecheck           # tsc --noEmit over the generated wire declarations
python3 tools/run_tests.py  # npm test as a pass/fail gate
```

The component gate is **both** `npm test` and `npm run typecheck`:
`kc project test --project vscode-desktop`, with `kc project setup --project vscode-desktop` first
on a cold tree. Host-bound behaviour — that the container renders, that the icons and the badge
read right, which window a folder lands in, that an install and reload land — **cannot** be
validated here: [`docs/testing.md`](docs/testing.md) lists it, and do not claim any of it as
sandbox-verified.

`kc project build --project vscode-desktop` runs the packaging script CI runs, staging the VSIX and
its version manifest into `build/` — which the `kubecoder-manual` image expects to exist
([`docs/packaging.md`](docs/packaging.md)).
