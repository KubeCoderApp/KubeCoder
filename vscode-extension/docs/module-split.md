# The vscode-free module split

The central constraint on this subproject: decision logic must be unit-testable with **no live VS
Code host**, under plain `node --test`. That single rule decides where every function lives.

**Only `extension.js` may import `vscode`. Everything under `lib/` is `vscode`-free.** If you reach
for `vscode` inside `lib/`, the split is being broken — move the host call up to `extension.js` and
pass plain data down.

## What is in `lib/`

Three flavours of `vscode`-free, by what they are allowed to touch:

- **Pure — imports nothing, performs no I/O.** `lib/plan.js` (`planRestore`, the boot-restore
  scoping/ordering/dedupe pipeline; `planOpen`, the live open-on-event decision; `acceptsSignal`,
  the window-id routing predicate `planOpen` composes), `lib/terminal.js` (`buildTerminalOptions`,
  the `createTerminal` options object, and `sessionNameOfTerminal`, the read-back of the panel
  identity those options inject), `lib/title.js` (`composeWindowTitle`, the rendered title
  value) and `lib/warnings.js` (the warning surface's rendering and flow decisions:
  `warningPresentation`/`syncingPresentation` for the status-bar item, `buildNotification` and
  `followNotification`, the startup notification's copy and its follow-up, the two sync dialogs'
  copy and buttons, the choice→mode maps, `afterSyncOutcome`, the post-sync routing, and
  `failureCause`, the named cause a non-ok controller outcome is reported with). Fully
  unit-assertable against object literals, `followNotification` against a stub thenable.
- **Node I/O only.** `lib/sessions.js` (`fetchSessions`, the quiet-failure one-shot HTTP read over
  `node:http`, never assuming a global `fetch`), `lib/events.js` (`startOpenSessionConsumer`, the
  long-lived SSE consumer over the same loopback surface — never throws, reconnects with capped
  backoff, cancellable) and `lib/controller.js` (`readControllerConfig`, `fetchEnvironment`,
  `requestSync` — the client of the controller's surface ①, over `node:http` or `node:https` by the
  origin's scheme, resolving a decoded body, a controller problem carrying its `type` slug, or a
  named failure).
- **One Node built-in each.** `lib/window.js` (`node:crypto`: `mintWindowId`, this window's opaque
  per-activation token, and `declaredEventsPath`, the subscribe path that declares it) and
  `lib/envname.js` (`node:fs`: `readEnvName`, `watchEnvName`, and the `isEnvNameEvent` filename
  filter the watch applies).

## What is in `extension.js`

Only the host glue that cannot run under `node --test`: `activate` / `deactivate`, the command
registration, the output channel, the shared `openPanel` create path, the window-id injection onto
`context.environmentVariableCollection`, the SSE-consumer wiring, the warning-surface wiring (the
status-bar item, the startup notification, the two modal sync dialogs and the flow's in-flight
serialization), and the title-variable registration.

## The seam for `vscode` *values*

Some `lib/` logic needs a value only `vscode` can construct. The value is built in `extension.js`
and passed **in** as plain data, rather than the module importing `vscode` to build it itself.

The worked example is the sparkle icon: `extension.js` constructs the `ThemeIcon` and hands it to
`buildTerminalOptions` as `iconPath`, so the whole terminal-options shape — the persistence opt-out
included — stays assertable with no host. The window shape is reduced the same way before it
crosses into `composeWindowTitle`: `folderName` as a string and `workspaceFile` as a plain
`{scheme, path}` object, never the `Uri`.

The startup notification's `Thenable` crosses the seam as itself: `extension.js` calls
`showWarningMessage` and hands what comes back to `followNotification`, which owns both of its arms
— the Sync press and a host that rejects rather than resolving to a dismissal. `extension.js` does
not await that chain, so nothing downstream catches it; keeping both arms in `lib/` is what puts
the rejection one under `node --test`.
