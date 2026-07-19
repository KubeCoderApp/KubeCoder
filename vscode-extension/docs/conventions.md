# Conventions — module layout & scope

What this extension is, how its modules are split, and the testability rule that drives the
split.

## What it is, and what it is not

The extension's remit is to make the env pod's state **visible in the VS Code window connected
to it**. Everything the pod knows — which sessions are alive, what the environment is called —
already exists pod-side; what is missing is any path by which the reconnecting window learns
it. The extension is that path, and only that path. It carries state **into** the UI; it never
changes the state itself.

Two things live under that remit today:

- **Session panels** (D095). The worker already revives the sessions themselves on a pod
  restart (`RestoreAll`, D069), but that revival is pod-side and VS Code's reconnecting window
  has no idea those sessions exist, so the panels are gone. The extension reads the live
  sessions and reopens a panel per session, freshly attached. It never starts, stops, or
  recreates a session.
- **The window title** (D175). The extension contributes a single window-title variable
  carrying the environment's identity, so the operator can tell two env windows apart at a
  glance. It contributes the variable and nothing more — the `window.title` template is the
  operator's. See [window-title.md](window-title.md).

Both halves are **reads**: the worker's unauthenticated localhost surface
`GET http://127.0.0.1:44556/local/sessions` (D071) and the per-pod env-name file. Neither
changes a wire contract.

It is a **companion to D073, not a reversal of it.** D073 bars the worker from delivering VS
Code config/task files into operator `/work/<repo>` trees; this extension is installed
*programmatically* into KubeCoder-owned VS Code server infrastructure (D095), honours no
VS-Code config file, and touches no operator tree — so a future reader should not delete it as
a D073 violation. The window title holds that line rather than crossing it: the value is
**contributed** through a workbench command, so the extension writes no settings file
anywhere, and the operator's own `window.title` stays the only place a template lives.

## The vscode-free testability split

The central constraint: decision logic must be unit-testable with **no live VS Code host**
(`node --test`). So only `extension.js` may import `vscode`; everything in `lib/` is
`vscode`-free. There are two flavours of `vscode`-free:

- **Pure — imports nothing, no I/O:** `lib/plan.js` (`planRestore`, the boot-restore
  ordering/scoping/dedupe logic; `planOpen`, the live open-on-event decision — well-formed +
  window-id + name-dedup + descriptor, no folder scoping, never takes focus; and
  `acceptsSignal`, the window-id routing predicate `planOpen` composes), `lib/terminal.js`
  (`buildTerminalOptions`, the `createTerminal` options object, and `sessionNameOfTerminal`,
  the read-back of the panel identity those options inject — the double-open guard's key) and
  `lib/title.js`
  (`composeWindowTitle`, the rendered `${kubecoderRootName}` value). Fully unit-assertable.
- **`vscode`-free but does Node I/O:** `lib/sessions.js` (`fetchSessions`, the quiet-failure
  one-shot HTTP read over `node:http`, never assuming a global `fetch`) and `lib/events.js`
  (`startOpenSessionConsumer`, the long-lived open-session SSE consumer over `node:http` — same
  loopback surface, no token, never throws, reconnects with capped backoff, cancellable).
- **`vscode`-free, `node:crypto` only:** `lib/window.js` (`mintWindowId`, this window's opaque
  per-activation token; `declaredEventsPath`, the SSE subscribe path that declares it). The
  *injection* of that token needs `vscode`, so it stays in `extension.js`; minting and declaring
  do not, so they are unit-assertable.
- **`vscode`-free, `node:fs` only:** `lib/envname.js` (`readEnvName`, the quiet-failure read of
  the per-pod display-name file; `watchEnvName`, the directory watch that signals a rename;
  `isEnvNameEvent`, the `.tmp` filter that watch applies). Driven in tests against a real
  `mkdtemp` directory, so both the read semantics and the filter are assertable.

`extension.js` holds only the host glue that cannot run under `node --test`: `activate` /
`deactivate`, the command registration, the output channel, the shared `openPanel` create path,
the window-id injection onto `context.environmentVariableCollection`, the SSE-consumer wiring,
and the title-variable registration.

The seam discipline for `vscode` *values*: the sparkle `ThemeIcon` is constructed in
`extension.js` and passed **into** the pure `buildTerminalOptions` as `iconPath`, so the
terminal-options shape (including the persistence opt-out) stays unit-assertable without
`vscode`. Logic that needs coverage belongs in a `lib/` module; if you reach for `vscode`
inside `lib/`, the split is being broken.

## Workspace extension kind

`package.json` declares `extensionKind: ["workspace"]` and `capabilities.untrustedWorkspaces.
supported: true`. The workspace kind is load-bearing: the extension must run **pod/remote-side**
to reach `127.0.0.1:44556` inside the env pod, not on the operator's local UI host. Declaring
untrusted-workspace support means it needs no workspace-trust seeding to activate (D095).
