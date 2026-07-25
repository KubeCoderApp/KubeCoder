# Code style

A small, dependency-light VS Code extension in plain CommonJS JavaScript. There is no transpile or
bundle step beyond `vsce package`, and no lint/format stack — keep it small and self-contained. The
rules below describe what the existing code does, so new code matches it.

Which module may import what is a separate rule: [module-split.md](module-split.md).

## CommonJS + strictness

- CommonJS modules (`require` / `module.exports`), `'use strict'` at the top of every file.
- Node built-ins are imported with the `node:` prefix (`require('node:http')`).
- No runtime dependency may be added — see [packaging.md](packaging.md) for why the rule is
  load-bearing rather than taste.

## Quiet-failure logging

The read layers fail quietly by design, and each failure path is named so it is diagnosable:

- `lib/sessions.js` logs a single `console.warn` naming the cause on each failure path (refused,
  timeout, non-200, parse, shape) and resolves `[]`. `lib/events.js` and `lib/envname.js` follow the
  same shape.
- `readEnvName` is the one deliberate silence: an absent file is **not** logged, because it is the
  state every unnamed environment is permanently in and a warning there would fire on every read.
  Every other failure logs its cause once.
- The host wiring uses a `vscode.window.createOutputChannel('KubeCoder Session Restore')`, pushed
  into `context.subscriptions` so the host disposes it on deactivate.

## Never echo secrets

The extension dials only `127.0.0.1:44556`, sends no token, and injects only non-secret values into
its terminals. Both injected values are labels, not credentials: the window token is opaque and
authorises nothing, and the session name is the worker-chosen name of the session a panel is
attached to.

Env vars this extension injects take the **`KUBECODER_VSCODE_`** prefix. That marks them as the
extension's own and keeps them clear of the `KUBECODER_`-prefixed names the worker owns and reads —
`KUBECODER_SESSION_NAME` in particular is the worker's, exported into the tmux session environment
at launch and expanded into Claude's MCP session-name header.

## Error handling

- **Activation must never throw**, with the single documented exception in
  [restore-flow.md](restore-flow.md).
- The HTTP read settles its promise exactly once (a single-settle guard) and removes its listeners
  and destroys the socket on every terminal path, so a late callback after a timeout-driven destroy
  is a harmless no-op and `node --test` exits cleanly.
- Do not swallow errors elsewhere. The quiet-failure paths above are deliberate; everywhere else a
  failure should surface.

## Verbatim compares

Path scoping and the window-id compare both use verbatim string comparison — no normalisation, no
`realpath`, no case-folding — mirroring the worker's D082/D087 discipline. cwd scoping adds an
`F + "/"` path boundary so a string prefix that is not a path boundary does not match.
