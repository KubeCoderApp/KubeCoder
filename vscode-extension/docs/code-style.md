# Code style

This subproject is a small, dependency-light VS Code extension in plain CommonJS
JavaScript. There is no transpile or bundle step beyond `vsce package`, and no heavyweight
lint/format stack — keep it small and self-contained. The rules below describe what the
existing code does so new code matches it.

## Module layout

The central constraint is a three-way split so the decision logic is testable with no live
VS Code host:

- **`lib/plan.js`** — **pure**, `vscode`-free decision logic. It imports nothing, performs
  no I/O, and takes/returns plain data. `planRestore(sessions, workspaceFolders,
  openTerminalNames)` returns the ordered list of panel descriptors to open.
- **`lib/sessions.js`** — **`vscode`-free** quiet-failure HTTP read over Node's built-in
  `http` module only (never assume a global `fetch`). It returns the parsed session array,
  or `[]` on every failure; it never rejects.
- **`extension.js`** — the thin `vscode`-aware wiring (`activate`/`deactivate`, the command
  registration, and the create/send/show loop). This is the **only** module that imports
  `vscode`.

Keep `vscode` out of `lib/`. Logic that needs unit coverage belongs in a `lib/` module;
`extension.js` holds only the host glue that cannot be unit-tested under `node --test`.

## CommonJS + strictness

- CommonJS modules (`require` / `module.exports`), `'use strict'` at the top of each file.
- Node built-ins are imported with the `node:` prefix (`require('node:http')`).

## Dependencies

- **Zero runtime dependencies** — only the host-provided `vscode` module is available at
  runtime. Do not add a runtime dependency.
- `devDependencies` are exactly `@vscode/vsce` (packaging) and `@types/vscode` (editor
  types). `@types/vscode` is pinned to the `engines.vscode` floor (`~1.75`), **not** a
  floating `^` that would resolve up to the deployed server version and let a sub-floor API
  typecheck cleanly.

## Quiet-failure logging

- The read layer logs a single `console.warn` line naming the cause on each failure path
  (refused / timeout / non-200 / parse / shape) and returns `[]`.
- The wiring uses a `vscode.window.createOutputChannel('KubeCoder Session Restore')` for its
  diagnostics, pushed into `context.subscriptions` so the host disposes it on deactivate.
- Never echo secrets. The extension dials only `127.0.0.1:44556`, sends no token, and injects
  no environment variables into the terminal (no `env` block on `createTerminal`).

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
