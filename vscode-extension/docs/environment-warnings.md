# Environment warnings, and the restart the operator presses

The controller records an environment's issues on the environment itself — the refusal that put a
`.kubecoder/config.yaml` on the recovery floor, a `state/` chown it could not apply — and the
environment is running either way. A VS Code window attached to such a pod showed nothing at all. This is the surface that closes that gap, and the restart behind it is the
extension acting back on its own environment, under the boundary in
[conventions.md](conventions.md).

## Three reads, and no schedule

Every read is one `GET /environments/{envId}` through `lib/controller.js`, and the surface takes
exactly three kinds:

- **the activation read**, on the same activation as the restore;
- **the setup-finished read**, when the pod's advisory setup sequence leaves `running` (below);
- **the post-restart re-read**, after a restart this extension started is accepted (below).

There is no schedule behind any of them: no timer, no poll, no watch, no re-read loop — and a bounded
retry would be a loop. So a `kc env restart` run from a terminal still changes nothing on screen, and
an issue arising at any other moment waits for the next window's activation read. That staleness is
accepted rather than paid for with a watcher.

Every read runs through `readAndPresentIssues`, which is the only thing that touches
`lastEnvironment`, and `ok` is the only outcome that touches the surface: a failed read is **not** an
empty list, so a standing presentation is kept and the cause is logged under the name of the read that
took it. The activation read is wrapped the way the restore is, so no failure on this path can fail
activation. Three outcomes build no surface at all: a pod missing any of `KUBECODER_ENVIRONMENT_ID`,
`KUBECODER_CONTROLLER_URL` or `KUBECODER_ENV_TOKEN` (reported by variable **name**, never by value);
a failed read, under the same 10s timeout `kc`'s own controller client applies to every verb; and an
**empty** issue list.

**The reads are serialized** (`afterPendingSurfaceReads`), so the last read issued is the last one
applied. A pod whose setup has already finished answers the level on connect, which puts that read in
flight beside the activation read it followed; unserialized, the older snapshot can answer last and
put the surface back to the empty list it read before the failure — the exact staleness the second
read exists to remove, with the read taken.

## The setup-finished read

A window that activates while advisory setup is still running finds no issues and builds nothing, and
that is the ordinary case rather than a rare one: the tunnel VS Code connects through is a *gating*
setup step of seconds, while an `apt-get install` in the advisory sequence runs for minutes. Nothing
sequences activation against the pod's setup goroutines, so activation lands first as a matter of
course, and without a second read the window that was open for the failure is the one that never
hears about it.

So `startSetupProgressConsumer` (`lib/events.js`) subscribes to the worker's localhost
`GET /local/setup/events` at activation and takes **one** read when the phase is, or becomes,
`finished`. The channel is a level, so this window learns the transition however late it connects
([the worker's half](../../worker/docs/api/setup-progress-channel.md)); the consumer fires `onFinished`
once and stops itself, because a reconnect re-delivers that level and must not take a second read. A
sequence that never leaves `running` fires nothing and changes nothing on screen.

**No wait, retry or delay belongs on this side.** The worker flips the level only once the controller
has acknowledged holding the sequence's final status, so the read finds whatever that sequence
produced already projected onto the environment's issue list — which is the whole reason the moment
is defined where it is. An unconfigured pod reads nothing here either: the three variables are baked
into the pod, so the state that stopped the activation read is the state this read would find.

## One presentation path

All three reads go through `presentIssues`, and the **empty list** is the single decider: it builds
nothing where no surface stands and retires the item where one does. Otherwise the surface is rebuilt
in place when one stands, and stood up from nothing when none does, whichever read this is. Standing
one up is what fires the notification — the operator has to be *told*, not left to notice a status-bar
item appear — and a rebuild never fires one, so issues already announced are not announced twice.

The `kubecoder.environmentWarnings` registration is made once per activation and kept: re-registering
an id throws, and a surface retired and then stood up again reuses it. `applyWarningPresentation`
tolerates having no item, which is a reachable state rather than a bug — the setup-finished read can
retire the item while the restart flow is awaiting its dialog or its POST, on a fresher truth than
that flow holds, and the flow then has nothing to present on and reports no failure.

## The two surfaces

- **The status-bar item** stands for as long as the last read's list is non-empty. Its text reads
  `$(error) KubeCoder: 1 error and 2 warnings`, or `$(error) KubeCoder: Recovery mode` when the
  environment is in one (below); the codicon and the item background
  (`statusBarItem.errorBackground`, else `statusBarItem.warningBackground`) follow whether the list
  holds an error at all, and the summary counts each severity present. Its tooltip is the issue list,
  one line per issue.
- **A notification** carries the first issue, with the operator's own `(+2 more)` suffix when others
  exist, and a single **Restart** button. It fires with the surface it announces and nowhere else — so
  once per surface stood up, and never on a rebuild.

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

Because the surface takes the whole snapshot rather than the issue list, this stays keyed both ways:
a recovery environment carrying only some unrelated producer's error still says Recovery mode, and a
normal environment carrying the recovery entry's exact prose does not. The second is not a producible
state — it is the pin that nothing here parses issue text.

The restart explanation the dialog carries needs no recovery variant, because a restart is exactly
what takes a fixed file back out of recovery.

Both surfaces are entry points into one flow and neither restarts on its own. The command behind the
item's click, `kubecoder.environmentWarnings`, is registered in code and deliberately **not**
declared in `contributes` — alone among this extension's commands
([palette-commands.md](palette-commands.md)) — so the palette is not a third way in. The item and the
notification are the only two, which is why an environment reporting nothing cannot be restarted from
this window at all. (**KubeCoder: Stop Environment** *is* a palette entry, and it is a different
command with its own dialog — see [palette-commands.md](palette-commands.md).)

## One dialog, one verb

The dialog is shown **always**, from either entry point, before anything is sent. It names the
environment — its display name, or its env id when it has none — states the mode when it is
`recovery`, summarises the severities, appends `statusReason` when the environment carries one,
quotes the issues, and says what **Restart** does: it re-reads the configuration and recreates the
environment's pod, and an invalid configuration is refused with its error while the environment keeps
running. It claims nothing it cannot know — not which changes are pending, not whether any are, not
that the restart will fix anything.

There is one button, **Restart**; Cancel, Escape and a dismissal all fire nothing and re-read
nothing. There is no second dialog and no mode to choose: with one verb there is nothing a second
dialog could offer, and a refused restart mutated nothing, so the flow ends where it is.

The outcome router has exactly two answers. Any 2xx re-reads the environment; anything else —
`422 validation-error` carrying the composition error, `503 secret-catalog-unavailable`,
`409 conflict` or `409 admission-blocked`, or a transport failure — is reported once as an error
message reading `title — detail`, falling back to the problem's `type` slug when it carries no title
and to the transport reason when there is no problem document at all.

One in-flight promise serializes the flow: a second press while the dialog or the restart is under
way joins the running flow rather than opening a second dialog over it.

## The restarting state, and what retires the item

While a restart **this extension started** is in flight, the standing item becomes
`$(sync~spin) KubeCoder: restarting` **in place**, with the tooltip `KubeCoder restart in progress`
and no background colour — the issue list is not readable while the restart runs, and the severity
colour belongs to the warning presentation. No second surface appears, which is what lets the state
outlive a notification the operator already dismissed: the notification's thenable resolves once and
hands back no handle to the message. Every terminated branch — success, refusal, failure — applies
the warning presentation again, which is what takes the item back out of the restarting state.

An accepted restart triggers the post-restart re-read, which goes through the one presentation path
above like every other read. The restart itself is what clears the issue list
([the controller's clearing rule](../../controller/docs/state/issues-channel.md)) — the bring-up that
follows rebuilds it, so an environment that comes back reporting the same issues is reporting them
freshly, not failing to clear the old ones.

This is the one read whose failure is *expected*: the pod this window is attached to is being torn
down by the very restart that was accepted, so a read that never completes is the ordinary outcome
here, and the new pod's own activation read stands the surface back up.

**Retiring the item ends the flow, not the surface.** A Restart press on a notification still on
screen resurrects nothing — `runWarningFlow` refuses without an item, which is what makes the item the
flow's own gate. A later read that comes back non-empty stands a fresh surface up, notification
included, over the same command registration: the reachable sequence is an accepted restart whose
re-read found nothing, followed by a setup failure.

Whether the item renders over the tunnel, the codicon spins in place, and the modals hand back their
buttons is [host behaviour checked live](live-verification.md).
