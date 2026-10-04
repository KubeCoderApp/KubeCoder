# Confirmations and selections

How the bot gates an action before it happens — and the two steps that look like a gate but are not.
When the controller refuses an action instead, see [refusals.md](refusals.md).

## Confirm dialogs

Anything destructive or expensive raises a confirm dialog first. The affirmative follows the
**`Yes, <verb>`** pattern, paired with `« Back` ([navigation.md](navigation.md) has the routing):

| Dialog                        | Affirmative   | Renderer                |
| ----------------------------- | ------------- | ----------------------- |
| Delete an env                 | `Yes, delete` | `delete_confirm`        |
| Reset an env                  | `Yes, reset`  | `reset_confirm`         |
| Stop an env                   | `Yes, stop`   | `stop_confirm`          |
| Restart an env                | `Yes, restart`| `restart_confirm`       |
| Kill a stuck or errored env   | `Yes, kill`   | `kill_confirm`          |
| Stop a session                | `Yes, stop`   | `session_stop_confirm`  |
| Create an env (any repo pick) | `Yes, create` | `repo_create_confirm`   |
| Revoke a client's credential  | `Yes, revoke` | `client_revoke_confirm` |
| Delete a timer                | `Yes, delete` | `timer_delete_confirm`  |

Mechanically each is a **two-verb pair**: the trigger verb renders the dialog and calls nothing, and
the `…ok` verb does the work. The env-level triggers GET the env purely to resolve the display label
for the copy, so a GET failure refuses with no dialog and no side effect; the session, client and
timer ones resolve the name from the stash instead, and call nothing at all
([../runtime/callback-data.md](../runtime/callback-data.md)).

A confirm cancels back to the screen it was raised from, one level below the list: the env confirms to
that env's detail, the session confirm to that **session's** detail, the client and timer confirms
to that **client's** or **timer's** detail. A confirmed session stop renders the screen its row came
from — the Sessions list, or the Headless screen for a headless row: the stop removes the session,
so there is no detail of it left to land on. It re-lists nothing; the screen renders off the pushed set and the stopped session
leaves it when the next one arrives. A confirmed timer delete lands on the Timers list the same way:
the timer leaves it with its `timer-gone`. A confirmed revoke does re-list the clients, which nothing
pushes. The timer confirm names the timer by title **and** repo, since two projects can hold a timer
titled alike, and says it runs no more and cannot be restored. **Run now** asks nothing: it costs
one extra run and destroys nothing.

The **body copy is part of the language, not boilerplate** — it names exactly what the action does, so
the operator is never surprised:

- `delete_confirm` enumerates what is removed (the pod, the env storage, the LB IP, the `.home` DNS)
  and states that **the shared home is kept**.
- `reset_confirm` names the whole blast radius and the outcome — it wipes the env's storage
  (`/work`, the persistent home folders, the services' data), rebuilds from the manifest and brings
  the env back up — and **deliberately omits** the shared-home line, because reset never touches the
  shared home and mentioning it would only add noise.
- `stop_confirm` gates the *graceful* stop: it tears the pod down, and the env can be started again.
- `restart_confirm` names the price rather than the benefit: a restart applies the on-disk config by
  recreating the pod, so running sessions and tool-container state go with it. It also says that a
  config the controller refuses is reported **without** touching the running env, because that is the
  reason to tap it without hesitating. `Restart` sits on the running-env keyboard only — the
  controller refuses it on anything else.
- `kill_confirm` gates the *force*-kill; its copy is stronger and distinct, naming that the pod is
  **force-removed** to recover a stuck env. It stays generic across both of its callers
  ([button-rows.md](button-rows.md)).
- `session_stop_confirm` names what is lost: the stop removes the session and its slot, and it will
  not be restored.
- `client_revoke_confirm` names what is lost and what it costs to undo: the credential stops working
  on the next request, and the machine holding it has to enrol again to get another. Only a
  **minted** client's detail carries the control that raises it — a chart-provisioned client's detail
  says how it *is* revoked (drop its chart entry and redeploy) instead of offering a button the
  controller would refuse, so the missing control reads as a fact rather than an omission.

### Confirm every create

In the create flow, **every** repo pick raises `repo_create_confirm` naming the exact `owner/Name`, and
creates only on explicit confirm — from the recents list and from a typed fuzzy search alike, and even
for a single match. `pick_repo` does not branch on where the candidate came from: it renders the
confirm and stays in `AWAITING_REPO` so the affirmative resolves against the same candidate stash.

An earlier rule exempted a recents pick as "an explicit selection, not a guess". The surviving
rationale is the stronger half: the gate is a thin UI guard in front of a **heavyweight** action
reached by a **single tap**, and that is as true of the recents list as of a search. A misfire costs a
whole environment build, and naming the exact `owner/Name` is the last chance to notice one.

Backing out returns to the picker the operator came from — recents or matches — which is why the
picker's **title** is stashed alongside its candidate list rather than re-derived from the search
query: a recents pick has no query, and re-deriving one would render an empty `Matches for “”`.
`confirm_back` re-renders from the stash with **no new controller call**, and misses safely when its
generation has been superseded.

### The launch-folder picker is a selection, not a gate

Start-new is not confirmed — starting a session is a non-destructive append — but it does present a
**selection** step (D104). Tapping `Start new` fetches the env's launch-cwd candidates: with **≥1** it
renders `launch_cwd_picker` and starts the session in the tapped folder; with **none** it skips the
picker and starts directly cwd-less, so there is no empty-picker dead end. Being a choice rather than a
gate, it carries no `Yes, …` affirmative.

### The rename capture is not a gate either

Rename opens `rename_prompt` — a `Clear` control and `« Back`, no affirmative — and the next text
message the operator sends becomes the new display name. `Clear` renames to an empty name, which the
controller treats as a reset back to the `env_id`. Setting a name is non-destructive, so there is
nothing to gate. Where the refreshed card lands, and what happens to the prompt afterwards, is in
[typed-input.md](typed-input.md).

### The enrollment prompt is the gate, and there is nothing behind it

A machine holding no credential asks to be enrolled, and the bot sends an approve/deny prompt to
its alerts chats as an alert ([../runtime/event-rendering.md](../runtime/event-rendering.md)). **Approve** mints, immediately —
there is no `Yes, …` step after it, because this message *is* the gate. It earns that by naming
everything the operator needs before tapping: the name asking, the **verification code** to compare
against the screen of the machine in front of them, and — when that name already holds a credential —
that approving replaces it and the old one stops working at once.

Both controls resolve the request, and the prompt is edited **in place** into one of three
button-less terminals, so what happened is stated on the message that was tapped and it cannot be
tapped twice: *approved* (the credential is minted and the machine collects it on its next poll,
once), *denied* (nothing was minted; the machine can ask again under another name — denying is how a
wrong name is corrected, since the prompt cannot rename it), and *closed*, for an answer the
controller no longer holds a pending request for. The terminals name no client, and none is needed:
the edited message is which request resolved.

### The one destructive action with no confirm

The issues notification's `Clean up` runs the **env-level bulk** repo cleanup with no dialog in front
of it. That is a deliberate exception to the rule at the top of this page. A confirm earns its place by
naming what is about to happen — *which* env, *which* session — and a bulk action over copies the
controller has already established are unused has nothing equivalent to name.

A tap on an env whose copies are already gone is a `200` with the env unchanged, so it re-renders as
the terminal, button-less line rather than an error. A `409` — a copy whose on-disk location the
controller refuses to delete — sets the refusal as a banner above the alert, its button kept
([refusals.md](refusals.md)).
