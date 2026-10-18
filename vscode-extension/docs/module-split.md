# The vscode-free module split

The central constraint on this subproject: decision logic must be unit-testable with **no live VS
Code host**, under plain `node --test`. That single rule decides where every function lives.

**Only `extension.ts` may import `vscode`. Everything under `lib/` is `vscode`-free.** If you reach
for `vscode` inside `lib/`, the split is being broken — move the host call up to `extension.ts` and
pass plain data down.

## What is in `lib/`

Three flavours of `vscode`-free, by what they are allowed to touch:

- **Pure — pulls in no module, performs no I/O.** `lib/plan.ts` (`planRestore`, the boot-restore
  scoping/ordering/dedupe pipeline; `planOpen`, the live open-on-event decision; `planAttach`, the
  same decision for a session the desktop extension names
  ([panel-lifecycle.md](panel-lifecycle.md)); `acceptsSignal`,
  the window-id routing predicate `planOpen` composes; `isOwnLaunch`, the launch-id read that
  answers a frame before `planOpen` sees it), `lib/terminal.ts` (`buildTerminalOptions`,
  the `createTerminal` options object, and `sessionNameOfTerminal`, the read-back of the panel
  identity those options inject), `lib/title.ts` (`composeWindowTitle` and
  `composeEnvironmentName`, the rendered value of each contributed title variable) and
  `lib/warnings.ts` (the warning surface's rendering and flow decisions:
  `itemPresentation`, the one decider for what the status-bar item shows and whether one stands at
  all, and `restartingPresentation`, the in-place state a restart puts on it; `buildNotification` and
  `followNotification`, the notification's copy and its follow-up; `buildRestartDialog` and
  `restartConfirmed`, the dialog's copy and its one button; and
  `failureCause`, the named cause a non-ok controller outcome is reported with) and
  `lib/commands.ts` (the palette surface's shape: the `PROJECT_COMMANDS` table, each entry's argv or
  task fields, the work-root resolution behind their working directories, the two lifecycle entries'
  modal copy and button→act mappings — `buildStopDialog`/`stopConfirmed` and
  `buildRestartCommandDialog`/`restartCommandConfirmed` — the launched panel's `createTerminal`
  builder `buildLaunchedCommandOptions` together with `launchIdOfTerminal`, the read-back of the id
  it injects, and `projectTask` + `buildProjectTaskPresentation`, the `kc project` task's inputs).
  Fully unit-assertable against object literals, `followNotification` against a stub thenable.
- **Node I/O only.** `lib/sessions.ts` (`fetchSessions`, the quiet-failure one-shot HTTP read over
  `node:http`, never assuming a global `fetch`), `lib/events.ts` (`startSseConsumer` and the two
  channel consumers over it, `startOpenSessionConsumer` on the worker's loopback surface and
  `startEnvStateConsumer` on the controller's pushed env state — never throws, reconnects with capped
  backoff, cancellable; the dial itself is the caller's, handed in), `lib/viewers.ts`
  (`startViewerReporter`, the heartbeat POSTing this
  window's session-panel pids to the same surface — never throws, warns once per cause, cancellable;
  the panel pids themselves are `vscode` values the caller's `collect()` hands in, one keyed and
  deferred read per panel — and `windowProbe`, which races the caller's round trip to the window
  against its timeout before every report and counts the window connected while it answered within
  the answer horizon: [viewer-presence.md](viewer-presence.md)) and `lib/controller.ts`
  (`readControllerConfig`, `requestRestart`, `requestStop` and `openEnvStateRequest` — the client of
  the controller's surface ①, over `node:http` or `node:https` by the origin's scheme, resolving a
  decoded body, a controller problem carrying its `type` slug, or a named failure. Both writes are
  request-less POSTs and neither reads a body: any 2xx is acceptance. `openEnvStateRequest` is the
  odd one out — it *builds* the stream's request and hands it to `lib/events.ts` rather than sending
  it, which is what keeps the bearer out of the SSE reader).
- **One Node built-in each.** `lib/window.ts` (`node:crypto`: `mintWindowId`, this window's opaque
  per-activation token, `mintLaunchId`, the per-press token naming one launched panel, and
  `declaredEventsPath`, the subscribe path that declares the window id),
  `lib/envname.ts` (`node:fs`: `readEnvName`, the one-shot read that seeds the window title's
  display name) and `lib/project.ts` (`node:fs`: the `kc project` commands' filesystem
  half — the env-manifest read behind `resolvePrimaryRepoDir`, the repo-directory stat both it and
  the write ask, the manifest stat, `planProjectCommand` routing one invocation to
  run/offer/unresolved, and the starter manifest's text and write).

**No `lib/` module imports another at runtime.** The two behind the palette commands are the case
that matters: `extension.ts` resolves the work root out of `lib/commands.ts` and passes it into
`lib/project.ts`, because a value import between them would make the pure half testable only through
the filesystem half.

A **type-only** edge is a different thing and is allowed, because `import type` erases — nothing
reaches the emit and the flavours above stay literally true of the compiled modules
(`out/lib/{plan,terminal,title,warnings,commands}.js` require nothing at all). `lib/project.ts`
names `ProjectCommandSpec` from `lib/commands.ts` that way, and `lib/warnings.ts` names the outcome
union and the environment frame from `lib/controller.ts` and `lib/events.ts`. `vscode`'s own types
cross the same way ([typing.md](typing.md)): naming `Terminal` as a parameter type is not importing
the host module.

## What is in `extension.ts`

Only the host glue that cannot run without a `vscode` host: `activate` / `deactivate`, the command
registration, the output channel, the shared `openPanel` create path, the window-id injection onto
`context.environmentVariableCollection`, the two SSE consumers' wiring, the warning-surface wiring (the
status-bar item, the notification, the modal restart dialog, the flow's in-flight serialization and
the window-local restart-in-flight state), the palette commands' host halves (`runStopCommand` and
`runRestartCommand`, which show their modal and POST, `runLaunchedCommand`, which creates the panel
the session command *is*, `runProjectTask`, which builds the `vscode.Task` + `ShellExecution` and executes
it, and `offerProjectManifest`, which shows the offer and opens the written file in an editor), the
terminal half of the launch-id correlation (`openSessionName` and the `openSessionNames` /
`openSessionPanel` readers over it, `launchedPanelIds` over `vscode.window.terminals`, and the map
the recorded names live in), the viewer reporter's wiring
(`collectViewerPanels` over that same terminal set, the two `onDid*Terminal` subscriptions that
fire an off-heartbeat report, and the window probe, a `setContext` of `kubecoder.windowProbe`), and
the title-variable registrations.

None of that is untested: the harness in `test/support/` drives the real `activate()` against a
recording fake host ([testing.md](testing.md)). What it pins is the **wiring** — what was registered,
asked for and disposed — never what a real host does with any of it. The split above is what keeps
the decisions themselves out of here, and it is not weakened by the harness existing.

## The seam for `vscode` *values*

Some `lib/` logic needs a value only `vscode` can construct. The value is built in `extension.ts`
and passed **in** as plain data, rather than the module importing `vscode` to build it itself.

The worked example is the sparkle icon: `extension.ts` constructs the `ThemeIcon` and hands it to
`buildTerminalOptions` as `iconPath`, so the whole terminal-options shape — the persistence opt-out
included — stays assertable with no host. The `kc project` task's presentation is built the same way:
`extension.ts` passes the two enum members in and `buildProjectTaskPresentation` returns the object,
so the ruled presentation is assertable down to which enum member each field got. The window shape is
reduced the same way before it crosses into `composeWindowTitle`: `folderName` as a string and
`workspaceFile` as a plain `{scheme, path}` object, never the `Uri`.

The startup notification's `Thenable` crosses the seam as itself: `extension.ts` calls
`showWarningMessage` and hands what comes back to `followNotification`, which owns both of its arms
— the Restart press and a host that rejects rather than resolving to a dismissal. `extension.ts` does
not await that chain, so nothing downstream catches it; keeping both arms in `lib/` is what puts
the rejection one under `node --test`.

The absent-manifest offer follows that same worked seam: `showErrorMessage`'s thenable goes into
`followManifestOffer`, which owns the press arm (write the starter manifest) and the arm every other
response takes (write nothing). Keeping the decline in `lib/` is what makes "a dismissal writes
nothing" an assertion rather than a claim.
