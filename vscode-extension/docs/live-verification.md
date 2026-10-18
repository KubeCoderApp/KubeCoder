# What only a live env can prove

Some of this extension's behaviour lives inside the VS Code host and **cannot** be asserted under
`node --test`. It is live-verification only and needs the operator's live-cluster check. Do not
claim any of it as sandbox-verified.

The general boundary: real `createTerminal`, the sparkle icon, focus over the tunnel, the
`shellPath` launch actually starting `kc session attach`, real palette entries appearing under `F1`,
real notifications and their buttons, and what a live **reload** does to the serialization and the
per-create re-read. Below are the residuals specific enough to be worth naming, each with the check
that settles it.

## The panel identity

The unit tests pin the builder, the reader and the round trip against terminal-shaped fixtures, but
one link sits inside the host: that a real `createTerminal` **exposes the injected `env` back
through `Terminal.creationOptions`**, unchanged. The typings document `creationOptions` as the
options as originally passed; that the running workbench honours that for the `env` block
specifically is host behaviour, and no fake `Terminal` can establish it.

**The check:** start a session from a **terminal** (`kc session`), so the panel comes up through
`openPanel` carrying the injected identity, then re-run `kubecoder.restoreSessions`. Exactly one
panel per session must remain, with no second panel and no second tmux client attached. A regression
is visible as the duplicate panel, not as an error.

Run the check a second time on a session started from **KubeCoder: Start Claude Session**, and it
proves something else: that panel's identity is not in its own creation options — it arrives on the
open-session frame its `kc` emits ([launch-id-channel.md](launch-id-channel.md)), and every link in
that chain (the real picker, the real emit, the real attach) exists only in a live pod. Here too
exactly one panel per session must remain; a second one is the regression this channel closed, not
the expected outcome. Both legs are worth running — they pin different mechanisms.

The re-run exercises the read-back on its own, so it does not depend on the tab having been
retitled — but it should be run against a **retitled** tab anyway, since that is simply the normal
state once Claude sets a title.

**A third leg, for the attach.** With a session's panel open, hide the terminal panel entirely, then
press the desktop extension's attach arrow on that session. The terminal panel must come back with
that session's tab focused, and no second panel may appear. What the harness pins is the `show(false)`
call ([panel-lifecycle.md](panel-lifecycle.md)); that the host answers it by revealing a hidden
terminal panel rather than only raising a tab within a visible one is observation-only.

## The panel launch model

Everything downstream of `createTerminal` belongs to the host. Five things are observation-only:

- the tab **follows Claude Code's live title** and keeps updating as Claude changes it. That a
  nameless tab renders the OSC title at all is operator-attested, not derivable from this repo — and
  whether it lands there rather than in `${sequence}` depends on
  `terminal.integrated.tabs.title`;
- opening panels leaves **no `kc session attach` line in `~/.bash_history`** — read the file after a
  panel opens rather than trusting the visible scrollback;
- what the panel does when attach exits **non-zero**. Exit `3` (the session never appeared inside
  the 10s poll window) is the reachable one, and its stderr line must still be readable;
- that a launch failure is **visible**. `kc` failing to resolve off `PATH` should be unreachable
  since the pod spec sets it, but if the executable cannot be launched the panel must say so rather
  than sitting there empty;
- that the two command-panel launch models behave as they are meant to, since neither is pinnable
  under `node --test` — both are properties of what VS Code does with a terminal:
    - **Start Claude Session dies with its session.** Leave the session, or cancel out of the
      picker, and the tab must close rather than drop you at a prompt in a panel you did not ask
      for — the whole reason the entry launches its command instead of typing it.
    - **A `kc project` panel outlives its command.** Run a failing **KubeCoder: Build Project** and
      the panel must still be there with the output in it. Record **which trust state** the window
      was in, and run it in both: these verbs are `vscode.Task`s, task execution is among the
      capabilities VS Code disables in Restricted Mode, and
      `capabilities.untrustedWorkspaces.supported: true` ([conventions.md](conventions.md)) makes a
      never-trusted folder a supported state rather than a corner. A pass in a trusted window says
      nothing about the other one, and what it would hide is a verb that does nothing visible at
      all.

**The never-trusted window** is the half of that last bullet the pod cannot hand you: workspace trust
belongs to the **local** VS Code, keyed on the folder URI, and none of it is in the env pod. The
pod's `~/.vscode-server` carries the server half only — `cli/servers/Stable-<commit>/server/out/vs/`
holds `base`, `platform` and a `workbench/` of `api` and `contrib`, the extension host, with no
workbench UI under it — and its `data/` records no trust decision anywhere: `data/User/globalStorage/`
holds per-extension storage and no `state.vscdb`, and the one settings file the pod owns,
`data/Machine/settings.json` (a symlink into `~/.vscode-server-shared/`), carries the `window.title`
template and nothing else. So the state is **made, not cleared**: create a directory the local VS Code
has never opened — `mkdir ~/trust-probe` in a pod shell is enough — then **File → Open Folder…** onto
it in the attached window and answer **No, I don't trust the authors**, leaving the *trust the authors
of all files in the parent folder* box unticked. The window comes back in Restricted Mode, which the
status bar names and **Workspaces: Manage Workspace Trust** both confirms and undoes; where no prompt
appears at all, that same editor is where the already-trusted ancestor shows, or trust switched off in
the client's own settings. Which folder is open does not move the check — these verbs run in the env's
primary repo from `env.json`, never in `workspaceFolders[0]`
([palette-commands.md](palette-commands.md)) — and a verb that does nothing visible is read the way
the no-folder check below reads one.

## The terminal-panel toolbar button

**KubeCoder: Start Claude Session** is contributed a second time as a title action in the terminal
panel's view title menu — `view/title`, `when: view == terminal`, `group: navigation@0`. The suite
pins the manifest against the registered id; the workbench that reads it is out of reach, and two
things sit there:

- that the entry **renders in the terminal panel's toolbar at all**. A `when` clause the workbench
  never satisfies leaves no button and no error, and the manifest reads exactly the same either way;
- **where `navigation@0` lands the button relative to the built-in `+`.** The order number ranks the
  entry inside its group; whether that carries it ahead of the workbench's own new-terminal button
  is the workbench's to honour, and no manifest can promise it.

**The check:** in an attached window, open the terminal panel and read its toolbar — a sparkle button
must be there, hovering as **KubeCoder: Start Claude Session**, and pressing it must open a session
panel the way the palette entry does. Record which side of the `+` it came up on: left of it is what
`navigation@0` asks for, and right of it — or under the `…` overflow — is the second residual
resolving the other way, an entry that works with a placement that was not the one asked for. Confirm
in the same pass that `F1` still offers the entry under that same title, since the button and the
palette are two ways into one contributed command.

## The `kc project` palette commands

The routing, the guard set, the reports and the starter manifest's text are all pinned under
`node --test` against a temporary directory. What is not:

- that the entries **appear** under `F1` as `KubeCoder: …` and reach their handlers — a contributed
  id binds to a registered one only in a running host, and a mismatch shows up as an entry that does
  nothing, not as an error;
- that a verb **runs at all in a window with no folder open**. The task is executed at
  `TaskScope.Workspace`, and whether the host honours that scope with no workspace behind it is the
  host's; the empty window is a state the extension contemplates elsewhere (`establishWindowTitle`,
  `runRestore`), so it is reachable rather than hypothetical. The fake host's `executeTask` resolves
  unconditionally, which is why the suite is green either way;
- that the host **accepts the constructed task and runs its command line**. The suite pins the
  `Task`, the `ShellExecution` and the presentation the extension hands over, but a task the host
  declines, or a shell that never starts it, surfaces as a palette entry that does nothing visible
  rather than as an error. Terminal reuse is host-side for the same reason: `panel: dedicated` keys
  it on the label, so a second **Build Project** must land in the terminal the first one used while
  **Test Project** opens its own;
- that the absent-manifest **notification** renders with its `Create project.yaml` button, and that
  the host hands the press back as that button's own label;
- that accepting really **lands the file** at `<primary repo>/.kubecoder/project.yaml` and
  **opens it in an editor**, and that declining leaves nothing behind;
- that the working directory is the repository the environment is *for*. The join of `repoDirs[0]`
  onto the work root is unit-pinned, but only a live env has a real `env.json` behind it.

**The check:** in an env whose primary repo has no `.kubecoder/project.yaml`, run **KubeCoder: Build
Project** — the notification must name that repo's path; dismiss it and confirm no file appeared;
re-run and press the button, and the created file must open in the editor at that path. Then run
**KubeCoder: Project Info**, which is ungated, and confirm it reports the primary repo rather than
some other directory — its output must be there, whole, in a terminal of that verb's own. Run it
twice and then run **Build Project**: the second *Info* reuses the first's terminal, *Build* does
not.

**The no-folder check:** in the attached window, **File → Close Folder** — the window stays on the pod
with nothing open — then run **KubeCoder: Project Info**, ungated so no missing manifest can
stop it short. Its terminal must come up with the report in it. Nothing appearing is this residual
resolving the other way rather than a mystery, and telling that apart from an entry that never reached
its handler is a log read: the extension writes `running kc project info in <primary repo>` to its
**KubeCoder Session Restore** output channel immediately before it hands the task over, so that line
with no terminal is the host declining a `TaskScope.Workspace` task with no workspace behind it —
what the fake host's unconditional `executeTask` cannot show — and no line at all is the entry, not
the scope. The channel is written to disk in the pod too — but not under the newest
`data/logs/<timestamp>/`, which is as often a CLI or agent-host session carrying no `exthost*` at all
(seven of this pod's ten are, and the agent-host directory lands seconds *after* the window's). Take
the newest match across all of them:
`ls -t ~/.vscode-server/data/logs/*/exthost*/output_logging_*/*'KubeCoder Session Restore.log' | head -1`.

## The window title

`lib/title.ts` pins every rendered string and `lib/envname.ts` pins the seed read, but
three things sit entirely inside the host:

- that the workbench **accepts** `registerWindowTitleVariable` at all — an undocumented command with
  no stability contract, so its continued existence is checked by running it, not by a type;
- that **either** variable resolves inside a real `window.title` template, rendering its composed
  value rather than an empty segment or the literal `${kubecoderRootName}` /
  `${kubecoderEnvironmentName}` — the host accepting a *second* registration is itself unproven
  here, since the fake host records the call rather than honouring it;
- that a live `kc env rename` **re-renders the title with no window reload** — the reactive half of
  the context-key mechanism. The suite proves a pushed frame carrying the new name re-sets both
  context keys; that the workbench then repaints the title bar is the host's.

**The check:** open a window on a named env and on an unnamed one and compare against the rendering
tables in [window-title.md](window-title.md), with a `window.title` naming each variable in turn,
then `kc env rename` the live env and watch both titles change without touching the window.

## Window-id routing

The unit tests cover the predicate, the frame projection and the declaration, but **not** the
premises underneath them: that each window runs its own extension host, and that the
`KUBECODER_VSCODE_WINDOW_ID` it injects reaches *only* that window's terminals across a shared
remote tunnel. Nothing in this repo can assert either. The minted id is written to the output
channel so it can be read back during the check.

**The check has three legs:**

1. **Two windows, one env.** Echo `KUBECODER_VSCODE_WINDOW_ID` in a terminal in each. Two different
   values is the whole premise; one shared value, or an empty one, refutes it.
2. **Create and reconnect.** Start a session from one window, and separately reconnect to an
   existing one (bare `kc session` → Reconnect → Enter). Both must open a panel in that window only.
   Reconnect is the leg most easily missed and goes through a *different* worker emitter, so a
   create-only check leaves it unverified.
3. **Reload one window**, then re-run `kc session` from a terminal that **predates** the reload.
   `EnvironmentVariableCollection` applies to newly created terminals, so what a revived terminal
   carries is itself runtime behaviour this repo cannot settle — which is exactly why it belongs
   here. Both outcomes are benign and which occurs is what this leg establishes: a **stale** id no
   live window declares reports not-deliverable, so `kc` attaches in place rather than announcing a
   panel that never appears; **no** id opens in every window. What must *not* happen is a session
   that opens nowhere while `kc` reports success — the failure routing-aware deliverability exists
   to remove.

## The warning surface

`lib/warnings.ts` pins every rendered string and every flow decision, but the surfaces themselves
belong to the host:

- that the **status-bar item renders in an attached window** — the severity background, the `$(error)` /
  `$(warning)` codicon and the multi-line tooltip — and that clicking it fires the registered
  command;
- that the **`$(sync~spin)` codicon actually rotates**, in both of the states that use it — a restart
  in flight and a setup still running — and that each swaps **in place** on the same item, rather
  than a second element appearing beside it;
- that the **notification** shows once with its Restart button, and that the **modal
  dialogs** — the warning surface's Restart and the palette's own Stop and Restart — render their
  message and detail and hand back the pressed button;
- that the surface **changes under the window**, with no reattach: an entry landing on the issue list
  while the window is attached must take the item over and announce itself, and the item must go
  again when the list empties. The wire leg under it is provable without a window — the controller's
  stream carries the frame either way — but a host redrawing a status-bar item mid-session is not;
- what the window does on an **accepted restart**: the pod this window is attached to is torn down
  mid-flight, so the stream stops with it — the expected outcome is no error in the dying window and
  a fresh surface in the window that reconnects to the new pod.

**The check:** start a dev env whose `.kubecoder/config.yaml` names a catalog service that does not
exist — the controller refuses that name and brings the env up on the recovery floor, carrying the
refusal as its one error entry — and open the window: the notification and the item must both
appear. Press Restart: the pod is recreated and the reconnected window shows what the environment
reports then. For the refusal leg, first break the config *inside the pod* (invalid YAML is enough —
the controller re-reads the checkout's copy), then press Restart: the refusal must arrive as
`title — detail` carrying the composition error, with the pod still running and the item back out of
its restarting state.

**The live-change check** needs a failure that lands *late*: put a package name that does not exist
in the env's `.kubecoder/config.yaml` `packages:` list, restart, and open the window as soon as the
environment comes up. The window attaches to an environment reporting nothing while its setup runs, so it
shows the *setup running* spinner and no notification; when the apt step fails, the item must take on
the failure and the notification must appear with it, naming the failed command. Fix the file and
restart to clear it — and watch the spinner go on its own as that pod's setup finishes.

## The viewer-presence round trip

The reporter's own behaviour is unit-covered, but the loop it closes with the worker is not: only a
live pod has a real `ptyHost` parenting real panels, and only a real editor connection can drop the
way the whole mechanism is built around ([viewer-presence.md](viewer-presence.md)). Three host facts sit
underneath it — that `Terminal.processId` resolves to the panel process's **own** pid (the tmux
client's, since `kc session attach` execs into tmux), that it is **one answer that never changes**
under a live panel (the reporter reads each panel once and reuses what came back), and that a
`ptyHost` is what parents that process — and no fake host establishes any of them.

**The check:** with a session panel open, disconnect the window (close the local VS Code, or drop the
network) and leave it disconnected for 4 minutes: a dropped network leaves the extension claiming
the panel until the window has gone 3 minutes without answering, and the worker waits out its 30 s
grace after the last claim. From a pod shell, `kc session status <name>` must
flip to `Not connected` and `kc session` in that session's directory must reconnect to it rather than
create a duplicate. Reconnect the window: the panel is gone — that is the accepted cost — and
reopening the session returns to the same conversation. Run it again with an **unclean**
disconnect — the client machine put in standby, or killed — because that is the case the window
probe exists for: VS Code keeps the extension host beating through its reconnection grace, so only
the window's 3 minutes without an answer let the panel go ([viewer-presence.md](viewer-presence.md#the-window-answers-first)).
The negative leg matters as much: attach a
session over `kubectl exec`, leave the window connected, and confirm that client is **never**
detached.
