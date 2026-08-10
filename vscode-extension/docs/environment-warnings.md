# Environment warnings, and the sync the operator presses

The controller records an environment's issues on the environment itself — a `.kubecoder/config.yaml`
naming a catalog service the catalog does not carry has that entry dropped from the composition and
a warning written down, and the environment starts anyway. A VS Code window attached to such a pod
showed nothing at all. This is the surface that closes that gap, and the sync behind it is the
extension acting back on its own environment, under the boundary in
[conventions.md](conventions.md).

## One read, at activation

Standing the surface up issues **one** `GET /environments/{envId}` through `lib/controller.js`, on
the same activation as the restore. Nothing re-reads the issue list on a schedule: this surface has
no timer, no poll, no watch and no re-read loop. An issue that arises later shows on the post-sync
re-read or on the next window's activation read, and a `kc env sync` run from a terminal changes
nothing on screen: only a sync this extension itself started changes the item, and that staleness is
accepted rather than paid for with a watcher.

The read is wrapped the way the restore is, so no failure here can fail activation. Three outcomes
build no surface at all: a pod missing any of `KUBECODER_ENVIRONMENT_ID`, `KUBECODER_CONTROLLER_URL`
or `KUBECODER_ENV_TOKEN` (reported by variable **name**, never by value); a failed read, under the
same 10s timeout `kc`'s own controller client applies to every verb; and an **empty** issue list,
which registers no command and creates no item, with nothing to re-check it later. The first two log
their cause.

The post-sync re-read below is the only other controller read this extension makes.

## The two surfaces

- **The status-bar item** stands for as long as the last read's list is non-empty. Its text reads
  `$(error) KubeCoder: 1 error and 2 warnings`, or `$(error) KubeCoder: Recovery mode` when the
  environment is in one (below); the codicon and the item background
  (`statusBarItem.errorBackground`, else `statusBarItem.warningBackground`) follow whether the list
  holds an error at all, and the summary counts each severity present. Its tooltip is the issue list,
  one line per issue.
- **A one-shot notification** at activation carries the first issue, with the operator's own
  `(+2 more)` suffix when others exist, and a single **Sync** button. It fires there and only there,
  never on a re-read.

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
- **The first dialog's lead line** becomes `Environment "X" is in recovery mode and reports …`.

The **notification deliberately does not** carry it: it quotes the channel and nothing else, and the
controller's recovery entry *is* the fat warning, refusal and remedy included, so a mode prefix there
would only restate the title it is already printing. That is also why the standing item is the mode's
home — the recovery entry is not guaranteed to be first in the list, so the notification can
legitimately lead with something else.

Because the surface takes the whole snapshot rather than the issue list, this stays keyed both ways:
a recovery environment carrying only some unrelated producer's error still says Recovery mode, and a
normal environment carrying the recovery entry's exact prose does not. The second is not a producible
state — it is the pin that nothing here parses issue text.

The restart explanation the dialogs carry needs no recovery variant, because a restart is exactly
what takes a fixed file back out of recovery.

Both surfaces are entry points into one flow and neither syncs on its own. The command behind the
item's click, `kubecoder.environmentWarnings`, is registered in code and deliberately **not**
declared in `contributes` — alone among this extension's commands
([palette-commands.md](palette-commands.md)) — so the palette is not a third way in. The item and the
notification are the only two, which is why an environment reporting nothing cannot be synced from
this window at all.

## The two dialogs, and the mode each button issues

The first dialog is shown **always**, from either entry point, before anything is sent: no pre-sync
signal says whether this environment needs a restart, so there is nothing to branch on. It names the
environment — its display name, or its env id when it has none — states the mode when it is
`recovery`, summarises the severities, appends `statusReason` when the environment carries one,
quotes the issues, and explains that clearing them needs the environment restarted. It claims nothing it cannot know — not which pending changes force a restart,
not whether one is pending at all, not that syncing will fix anything.

| Button | Mode sent |
| --- | --- |
| **Sync** | `safe-sync` |
| **Sync & Restart** | `full-sync` |

"Sync & Restart" goes straight out and reaches no second dialog. A `safe-sync` refused because a
restart-forcing change is pending opens the second one, discriminated by the problem's `type` slug
(`restart-required`) **and** by the mode that was sent — never by the status code, which the sync
route also answers on another slug. That dialog states the refusal's own `restartReason` when it
carries one — the controller's class-level prose, spliced into a sentence of the dialog's own
("The restart is needed because …") and otherwise rendered verbatim, since no consumer holds a
restart vocabulary of its own — and offers:

| Button | Mode sent |
| --- | --- |
| **Sync Without Restart** | `partial-sync` |
| **Sync & Restart** | `full-sync` |
| **Cancel** — the modal's own | nothing |

A choice here re-enters the same pass: the item returns to its syncing presentation, the mode goes
out, and its outcome routes exactly as the first one's did — re-read on success, error message on
failure.

There is no third dialog, structurally: only a `safe-sync` refusal opens the second, and neither mode
the second dialog issues is a `safe-sync`. A dismissed dialog fires nothing and re-reads nothing — a
refused sync mutated nothing, so there is nothing to re-read for. A sync that fails for any other
reason is reported once, as an error message naming the cause.

One in-flight promise serializes the flow: a second press while dialogs or a sync are under way joins
the running flow rather than opening a second dialog over it.

## The syncing state, and what retires the item

While a sync **this extension started** is in flight, the standing item becomes
`$(sync~spin) KubeCoder: syncing` **in place**, with the tooltip `KubeCoder sync in progress` and no
background colour — the issue list is not readable while the sync runs, and the severity colour
belongs to the warning presentation. No second surface appears, which is what lets the state outlive
a notification the operator already dismissed: the notification's thenable resolves once and hands
back no handle to the message. Every terminated branch — success, refusal, failure — applies the
warning presentation again, which is what takes the item back out of the syncing state.

A successful sync triggers the post-sync re-read, which rebuilds the item and its tooltip from the
fresh list and disposes the item when that list is empty. **A sync clears no issue**: no sync mode
writes the issue channel itself, and only the restart a `full-sync` initiates clears the list
([the controller's clearing rule](../../controller/docs/state/issues-channel.md)) — the bring-up
that follows rebuilds it. So the ordinary outcome of pressing **Sync** is the same issues
coming back and the item still standing. That is the correct post-sync state, not a failed sync; the
first dialog's copy is what tells the operator a restart is what clears them.

A **failed** re-read is logged and not reported: after "Sync & Restart" the pod this window is
attached to is being torn down, so a read that never completes is the expected outcome there, and the
new pod's own activation read stands the surface back up. The standing presentation is kept — a
failed read is not an empty list.

Once the item is retired the surface is over for this window: a Sync press on a notification still on
screen resurrects nothing.

Whether the item renders over the tunnel, the codicon spins in place, and the modals hand back their
buttons is [host behaviour checked live](live-verification.md).
