# Environment warnings, and the restart the operator presses

The controller records an environment's issues on the environment itself — the refusal that put a
`.kubecoder/config.yaml` on the recovery floor, a `state/` chown it could not apply — and the
environment is running either way. A VS Code window attached to such a pod showed nothing at all.
This is the surface that closes that gap, and the restart behind it is the extension acting back on
its own environment, under the boundary in [conventions.md](conventions.md).

## One stream, and no read beside it

The window's whole picture of its environment is `GET /environments/{envId}/state`: one connection
to the controller carrying the entire `Environment` as a snapshot when it opens and again on every
change ([the controller's half](../../controller/docs/surfaces/env-state-stream.md)). There is no
read, no timer, no poll and no re-read loop — so an entry landing on the issue list while this window
is attached reaches it without a reattach, and a `kc env restart` run from a terminal moves what is on
screen just as an operator's press does.

Its two halves sit in the two modules that already own them. `lib/controller.ts`'s
`openEnvStateRequest` builds the request — the origin from `KUBECODER_CONTROLLER_URL`, the transport
picked off its scheme, the bearer, and no timeout, because an idle stream is a healthy one — and
`lib/events.ts`'s `startEnvStateConsumer` owns the response, the reconnect and the teardown over the
shared reader ([open-session-events.md](open-session-events.md)). The reader never learns the token
and the client never logs it.

Three states build no surface at all, and each is the *absence* of an input rather than an answer:

- **A pod missing any of `KUBECODER_ENVIRONMENT_ID`, `KUBECODER_CONTROLLER_URL` or
  `KUBECODER_ENV_TOKEN`** subscribes to nothing, and the report names the absent variable by **name**,
  never by value. Nothing else on the activation path is disturbed.
- **A stream that is down** delivers nothing at all — which is why a disconnect can never be read as
  an empty issue list. The window keeps what it last knew while the reader reconnects indefinitely
  with capped backoff, a request that cannot even be built counting as one more retryable drop.
- **An empty issue list on an environment reporting no running setup** — the one *answer* of the
  three, and the one that retires a standing item.

A frame counts as an environment only if it carries the `issues` array the contract always sends;
anything else is dropped and named in the log, so a garbled stream is diagnosable rather than
silently presented.

## One presentation path

Every frame lands in `presentSurface`, and `itemPresentation` (`lib/warnings.ts`) is the single
decider for what the one status-bar item shows and whether one stands at all. A frame that yields no
presentation retires a standing item; one that yields a presentation rebuilds the item in place when
it stands and builds it from nothing when it does not.

The precedence is **restarting → issues → setup running**. A restart this window started owns the
item outright (below). Otherwise a non-empty issue list wins: it is the thing the operator can act on
and an item standing on it is the only live way into the restart flow, so a setup spinner never
stands in front of it. That leaves the setup state exactly one state to own — an environment
reporting nothing at all.

The `kubecoder.environmentWarnings` registration is made once per activation and kept: re-registering
an id throws, and an item retired and then rebuilt reuses it. `applyWarningPresentation` tolerates
having no item, which is a reachable state rather than a bug — a frame can retire the item while the
restart flow is awaiting its dialog, on a fresher truth than that flow holds, and the flow then has
nothing to present on and reports no failure.

## The two states the item stands in

- **Issues** — `$(error) KubeCoder: 1 error and 2 warnings`, or `$(error) KubeCoder: Recovery mode`
  when the environment is in one (below). The codicon and the item background
  (`statusBarItem.errorBackground`, else `statusBarItem.warningBackground`) follow whether the list
  holds an error at all, and the summary counts each severity present. Its tooltip is the issue list,
  one line per issue.
- **Setup running** — `$(sync~spin) KubeCoder: setup running`, tooltip `KubeCoder setup in progress`,
  no background, because nothing is being reported and no severity colour belongs on it. It is read
  off `Environment.setupRunning`, the controller's own answer to whether the pod's advisory setup
  sequence is still going, which is what lets a window attaching **mid-setup** show it with no start
  signal it could have missed.

A **notification** carries the first issue, with the operator's own `(+2 more)` suffix when others
exist, and a single **Restart** button. It is tied to the issue list rather than to the item: it fires
on the transition to a standing list and nowhere else, so issues landing under a setup spinner take
the item over *and* announce themselves, while a rebuild on a longer list announces nothing further.
Issues already announced are never announced twice.

An `EnvIssue` carries no id and no machine-readable discriminator
([the channel's contract](../../packages/kubecoder-contracts/docs/conventions.md)), so both surfaces
render **generically**: an entry is quoted verbatim as
`Severity: title — detail (YYYY-MM-DD HH:MM UTC)`, never re-worded or spliced into a sentence, and
rendering branches on the severity and on the presence of the two optional fields and on nothing
else. The vocabulary stays VS Code's own — its two severity backgrounds and its built-in codicons —
and none is invented here.

## Recovery mode is the one thing this surface says in its own voice

An environment KubeCoder refused the configuration of comes up on a minimal stand-in pod
([the controller's recovery-mode doc](../../controller/docs/lifecycle/recovery-mode.md)), and the dev
sitting in that pod is the whole audience for saying so. Two places say it, both a plain branch on
`Environment.mode` — the declared wire field, never the prose of the entry that explains it:

- **The standing item** reads `KubeCoder: Recovery mode` **in place of** the severity summary. The
  counts stay one hover away in the tooltip; the mode is what belongs standing in front of the dev
  for the life of the window. The codicon and background are unbranched, because a recovery
  environment always carries the controller's error entry and `errors > 0` already holds.
- **The dialog's lead line** becomes `Environment "X" is in recovery mode and reports …`.

The **notification deliberately does not** carry it: it quotes the channel and nothing else, and the
controller's recovery entry *is* the fat warning, refusal and remedy included, so a mode prefix there
would only restate the title it is already printing. That is also why the standing item is the mode's
home — the recovery entry is not guaranteed to be first in the list, so the notification can
legitimately lead with something else.

Because the surface takes the whole environment rather than the issue list, this stays keyed both
ways: a recovery environment carrying only some unrelated producer's error still says Recovery mode,
and a normal environment carrying the recovery entry's exact prose does not. The second is not a
producible state — it is the pin that nothing here parses issue text.

The restart explanation the dialog carries needs no recovery variant, because a restart is exactly
what takes a fixed file back out of recovery.

## The way in, and the one dialog

The item and the notification are the flow's only two entry points, and neither restarts on its own.
The command behind the item's click, `kubecoder.environmentWarnings`, is registered in code and
deliberately **not** declared in `contributes` — alone among this extension's commands
([palette-commands.md](palette-commands.md)) — so the palette is not a third way in. (**KubeCoder:
Stop Environment** and **KubeCoder: Restart Environment** *are* palette entries; each is a different
command with its own dialog, and the palette's Restart drives none of this surface's state — it sets
no in-flight guard and leaves the item saying whatever the environment last reported.)

**The issue list is the gate, not the item.** `runWarningFlow` refuses unless a list is standing, so
an item standing only on a running setup is no way in: there is nothing to quote and nothing to act
on, and a press does nothing at all. That is also what retires the flow when the list empties — a
Restart press on a notification still on screen resurrects nothing. It leaves the *item* free to
stand for the setup spinner, and leaves a later non-empty frame free to stand a fresh list up,
notification included, over the same command registration.

The dialog is shown **always**, from either entry point, before anything is sent. It names the
environment — its display name, or its env id when it has none — states the mode when it is
`recovery`, summarises the severities, appends `statusReason` when the environment carries one,
quotes the issues, and says what **Restart** does: it re-reads the configuration and recreates the
environment's pod, and an invalid configuration is refused with its error while the environment keeps
running. It claims nothing it cannot know — not which changes are pending, not whether any are, not
that the restart will fix anything.

There is one button, **Restart**; Cancel, Escape and a dismissal all fire nothing. There is no second
dialog and no mode to choose: with one verb there is nothing a second dialog could offer, and a
refused restart mutated nothing, so the flow ends where it is.

The outcome router has exactly two answers. Acceptance is silent; anything else — a
`422 validation-error` carrying the composition error, a `503 secret-catalog-unavailable`, a
`409 conflict` or `409 admission-blocked`, a transport failure, or a 2xx whose body would not decode
— is reported once as an error message reading `title — detail`, falling back to the problem's `type` slug when it carries no title
and to the transport reason when there is no problem document at all.

One in-flight promise serializes the flow: a second press while the dialog or the restart is under
way joins the running flow rather than opening a second dialog over it.

## The restarting state

A restart is **this window's own act**, so while one is in flight the item's state is window-local:
it becomes `$(sync~spin) KubeCoder: restarting` **in place**, with the tooltip `KubeCoder restart in
progress` and no background colour. Frames arriving under it are recorded and applied to nothing — the
window keeps its own state on screen — and the flag is set only *after* that presentation lands, so a
host call that failed to apply it cannot strand the item spinning.

No second surface appears, which is what lets the state outlive a notification the operator already
dismissed: the notification's thenable resolves once and hands back no handle to the message.

**Every** terminated branch — accepted, refused, failed — presents the last frame received, which is
both what takes the item out of the restarting state and the freshest state there is: the frames the
restart itself caused arrived while the flow held the item. An item still standing on the issues it
started with is a correct outcome, not a failed restart — an issue the restart did not clear is still
an issue, and the restart itself is what clears the list
([the controller's clearing rule](../../controller/docs/state/issues-channel.md)) with the bring-up
that follows rebuilding it.

An accepted restart tears down the pod this window is attached to, so the stream stops and the window
keeps the last state it was pushed until it goes with the pod; the new pod's own window subscribes
afresh.

Whether the item renders in an attached window, the codicons spin in place, and the modals hand back
their buttons is [host behaviour checked live](live-verification.md).
