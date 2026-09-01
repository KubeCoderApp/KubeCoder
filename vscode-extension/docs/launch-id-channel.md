# The launch-id channel (D201)

**KubeCoder: Start Claude Session** opens its panel before there is a session to name it after: the
`kc session --ui` picker running *inside* the panel is what decides which session it lands on, and
`--attach` puts that session in this panel rather than asking a window to open one. So the injected
identity every other panel carries at create time ([panel-lifecycle.md](panel-lifecycle.md)) cannot
be filled in here. With no identity at all the panel would be invisible to the double-open guard, and
a later **KubeCoder: Restore Session Terminals** would open a second panel onto the same tmux session,
attaching a second tmux client to it.

So the identity runs the other way round here: the extension injects a token it minted, `kc` puts that
token on the open-session signal it emits, and the frame coming back tells the extension which session
that panel is on.

## The chain

1. **Mint, per press.** `mintLaunchId` (`lib/window.ts`, a `randomUUID`) is called inside the command
   handler, so two presses in one window mint two ids. It is the other opaque token this window
   injects, and it is not the [window id](window-routing.md): a window id names a *window* and is
   compared for routing; a launch id names **one panel** and is never routed on.
2. **Inject, into that panel alone.** `buildLaunchedCommandOptions` puts it in the panel's own `env`
   block as `KUBECODER_VSCODE_LAUNCH_ID` (the `KUBECODER_VSCODE_` prefix, D106). It deliberately does
   **not** ride the window-wide `EnvironmentVariableCollection` the window id uses: the id is trusted
   as proof that the emitting `kc` *is* this panel's process, so handing it to every terminal in the
   window would make that proof meaningless.
3. **`kc` carries it.** The CLI reads it once per invocation into `Deps.VSCodeLaunchId` and sends it
   on every emitting route beside the window id. On `--attach` its **presence is what makes the emit
   happen at all** — see [worker/docs/sessions/open-transport.md](../../worker/docs/sessions/open-transport.md).
4. **The worker relays it.** The signal gains an optional `launchId` field, omitted when empty, and it
   carries **no routing meaning**: `opensession.Accepts` ignores it, so a signal is delivered and
   counted exactly as it would be without one
   ([worker/docs/api/localhost-subpath.md](../../worker/docs/api/localhost-subpath.md)).
5. **The window recognises its own.** `lib/events.ts` projects `launchId` on `windowId`'s terms — a
   non-string or empty value degrades to absent — and `isOwnLaunch` (`lib/plan.ts`) reports whether a
   well-formed frame carries a launch id this window minted *and still has a panel open for*. When it
   does, `extension.ts` records the frame's session name against that launch id and opens **nothing**:
   the session already has its panel.
6. **The guard reads both.** `openSessionName` takes a terminal's injected session name, or the name
   recorded against its launch id — the one identity `openSessionNames` maps over the live terminals
   for `planRestore`, `planOpen` and `openPanel`'s per-create re-read, and `openSessionPanel` finds
   on for the attach.

## Why the recording cannot outlive its panel

A recorded name is only ever reached *through* a live terminal: `launchIdOfTerminal` reads the id off
`Terminal.creationOptions` for each terminal in `vscode.window.terminals`, and a closed panel is in
neither list. So a session whose panel the operator closed drops out of `openSessionNames` by
construction — no close listener, no eviction step — and a later restore re-opens it, which is the
correct outcome. `launchedPanelIds` is read the same way, so a frame naming a panel that has since
closed is not "one of mine" either and takes the ordinary open path.

The map is in-memory and per-activation, like every other identity here: panels are transient, so
after a reload there are none of ours left to recognise.

## Two deliberate non-compositions

- **`isOwnLaunch` does not consult `acceptsSignal`.** The window that minted the id recognises it
  whatever window id the frame carries. A window whose window-id mint failed injects none, so its
  launch's frame is addressed to nobody and every window accepts it — the launching one still records
  it, and the [documented fail-open cost](window-routing.md) of a failed mint is left exactly as it is
  rather than made worse.
- **The emit is best-effort and never fails the attach.** The picker's two outcomes are not
  symmetric: creating already calls the daemon, while reconnecting to an existing session makes no
  daemon call otherwise and has to acquire one that can fail — a stale row on the picker's Reconnect
  tab is a 404, and the daemon may not answer. A failed emit is dropped and the attach proceeds. The
  whole cost is that the extension does not learn *that one* session's name, so that one panel
  double-opens exactly as a panel with no launch id would, and no worse.

## What is unchanged

An operator's own `kc session --attach`, in their own terminal, carries no launch id: it emits
nothing, exactly as before. Every frame that carries no launch id this window minted is decided by
well-formedness, window-id routing and name dedup exactly as it was — the launch-id read is a branch
in front of that path, not a change to it.
