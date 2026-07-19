# Code style

This subproject is a small, dependency-light VS Code extension in plain CommonJS
JavaScript. There is no transpile or bundle step beyond `vsce package`, and no heavyweight
lint/format stack — keep it small and self-contained. The rules below describe what the
existing code does so new code matches it.

The module layout and the `vscode`-free testability split are in
[conventions.md](conventions.md); this doc is the JS/Node style the modules follow.

## CommonJS + strictness

- CommonJS modules (`require` / `module.exports`), `'use strict'` at the top of each file.
- Node built-ins are imported with the `node:` prefix (`require('node:http')`).

## Dependencies

- **Zero runtime dependencies** — only the host-provided `vscode` module is available at
  runtime. Do not add a runtime dependency.
- `devDependencies` are exactly `@vscode/vsce` (packaging) and `@types/vscode` (editor
  types). `@types/vscode` is pinned to the `engines.vscode` floor (`~1.93`), **not** a
  floating `^` that would resolve up to the deployed server version. Nothing in this repo
  typechecks — there is no `tsconfig.json`, no `jsconfig.json`, no `// @ts-check`, and the
  gate runs only `npm test` — so the pin's effect is entirely on what an **editor's**
  language service resolves: it shows the author the API surface the extension actually
  declares support for. **When the floor moves, the pin moves with it**; that is what keeps
  the invariant "the types match the declared floor" true.

## Quiet-failure logging

- The read layer logs a single `console.warn` line naming the cause on each failure path
  (refused / timeout / non-200 / parse / shape) and returns `[]`.
- The wiring uses a `vscode.window.createOutputChannel('KubeCoder Session Restore')` for its
  diagnostics, pushed into `context.subscriptions` so the host disposes it on deactivate.
- Never echo secrets. The extension dials only `127.0.0.1:44556`, sends no token, and injects
  only non-secret values into its terminals — the `KUBECODER_VSCODE_WINDOW_ID` window token it
  mints at activation and sets on its `EnvironmentVariableCollection` is opaque and authorises
  nothing, and the `env` block on `createTerminal` carries only `KUBECODER_VSCODE_SESSION_NAME`,
  the worker-chosen name of the session that panel is attached to — a label, not a credential.
- Env vars this extension injects take the `KUBECODER_VSCODE_` prefix, which marks them as the
  extension's own and keeps them clear of the `KUBECODER_`-prefixed names the worker owns and
  reads — `KUBECODER_SESSION_NAME`, in particular, is the worker's, exported into the tmux
  session environment at launch and expanded into Claude's MCP session-name header.

## Error handling

- Activation must never throw. The top-level restore call is wrapped so any thrown/rejected
  error is caught and logged.
- The HTTP read settles its promise exactly once (a single-settle guard) and cleans up its
  listeners + socket on every terminal path, so a late callback after a timeout-driven
  destroy is a harmless no-op and `node --test` exits cleanly.
- Do not swallow errors elsewhere. The quiet-failure paths above are deliberate (EX-08);
  everywhere else a failure should surface.

## Verbatim path compares

cwd-scoping compares verbatim absolute strings with an `F + "/"` path boundary — no
normalisation or `realpath` (mirrors the worker's D082/D087 verbatim-compare discipline).
