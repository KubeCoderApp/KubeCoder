# Code style

A small, dependency-light VS Code extension in TypeScript. There is no lint or format stack — keep
it small and self-contained. The rules below describe what the existing code does, so new code
matches it.

Two neighbouring rules live in their own docs: which module may import what
([module-split.md](module-split.md)), and how the wire and host boundaries are typed
([typing.md](typing.md)).

## Modules

- ES module syntax (`import` / `export`), compiled to CommonJS ([compile.md](compile.md)). No
  `'use strict'` pragma at the top of a file: a TypeScript module is strict already, and the emit
  carries the directive.
- Node built-ins are imported with the `node:` prefix (`import * as http from 'node:http'`).
- A type-only edge is written `import type`, so it erases rather than adding a `require` to the
  emit — which several rules elsewhere depend on.
- No runtime dependency may be added — see [packaging.md](packaging.md) for why the rule is
  load-bearing rather than taste.

## Quiet-failure logging

The read layers fail quietly by design, and each failure path is named so it is diagnosable:

- `lib/sessions.ts` logs a single `console.warn` naming the cause on each failure path (refused,
  timeout, non-200, parse, shape) and resolves `[]`. `lib/events.ts` and `lib/envname.ts` follow the
  same shape.
- **Two deliberate silences**, each for a state an environment is permanently in rather than a
  failure. `readEnvName`'s absent file is not logged — that is every unnamed environment, and a
  warning there would fire on every read. The session read's **absent `sessions` key** is not
  logged either: the worker's empty list drops the key rather than sending `[]`
  ([worker/docs/api/localhost-subpath.md](../../worker/docs/api/localhost-subpath.md)), so the bare
  `{}` is exactly what a pod with no sessions answers, on every read. Every other failure logs its
  cause once.
- The host wiring uses a `vscode.window.createOutputChannel('KubeCoder Session Restore')`, pushed
  into `context.subscriptions` so the host disposes it on deactivate.

## Never echo secrets

The extension dials two surfaces, and only one of them carries a credential. The worker's loopback
surface on `127.0.0.1:44556` sends **no token** — the `127.0.0.1` bind is the boundary. The
controller's surface ① sends this pod's per-env self-action token as an `Authorization: Bearer`
header, built in `lib/controller.ts` from `KUBECODER_ENV_TOKEN`.

The token's **value** never leaves that header: not in a log line, a message, an error string or a
failure report. A missing or blank variable is reported by **name** —
`KUBECODER_ENV_TOKEN unset` — the way `kc`'s own precondition check reports it. The unit tests drive
the client with a fabricated token, never a real one.

The extension injects only non-secret values into its terminals. All three injected values are
labels, not credentials: the window token and the per-panel launch token are opaque and authorise
nothing, and the session name is the worker-chosen name of the session a panel is attached to.

Env vars this extension injects take the **`KUBECODER_VSCODE_`** prefix. That marks them as the
extension's own and keeps them clear of the `KUBECODER_`-prefixed names the worker owns and reads —
`KUBECODER_SESSION_NAME` in particular is the worker's, exported into the tmux session environment
at launch and expanded into Claude's MCP session-name header.

## Error handling

- **Activation must never throw**, with the single documented exception in
  [restore-flow.md](restore-flow.md).
- Each one-shot HTTP request — `lib/sessions.ts`'s read, `lib/viewers.ts`'s report and both of
  `lib/controller.ts`'s POSTs (its pushed-state stream is not one: it is opened, handed off and
  read elsewhere, and carries no timeout at all, because an idle stream is a healthy one) —
  settles its promise exactly once (a single-settle guard), and on every terminal path removes the
  `'response'` and `'timeout'` listeners and destroys the socket, so `node --test` exits cleanly.
  The `'error'` listener is **kept** attached on purpose: destroying a request can emit a late
  `'error'`, and an `http.ClientRequest` carrying no `'error'` listener throws it as an unhandled
  exception. The settle guard is what makes that late error a harmless no-op.
- Do not swallow errors elsewhere. The quiet-failure paths above are deliberate; everywhere else a
  failure should surface.
- `lib/controller.ts` is **not** one of those quiet layers. It never rejects — activation must not
  throw — but it logs nothing either: every outcome is returned to the caller, a decoded body or a
  controller problem carrying its `type` slug or a named failure cause, and surfacing the failure is
  the caller's job.

## Verbatim compares

Path scoping and the window-id compare both use verbatim string comparison — no normalisation, no
`realpath`, no case-folding — mirroring the worker's D082/D087 discipline. cwd scoping adds an
`F + "/"` path boundary so a string prefix that is not a path boundary does not match.
