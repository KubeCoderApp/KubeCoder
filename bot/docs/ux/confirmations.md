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
| Kill a stuck or errored env   | `Yes, kill`   | `kill_confirm`          |
| Stop a session                | `Yes, stop`   | `session_stop_confirm`  |
| Clear a session               | `Yes, clear`  | `session_clear_confirm` |
| Create an env (any repo pick) | `Yes, create` | `repo_create_confirm`   |

Mechanically each is a **two-verb pair**: the trigger verb renders the dialog and calls nothing, and
the `…ok` verb does the work. The env-level triggers GET the env purely to resolve the display label
for the copy, so a GET failure refuses with no dialog and no side effect; the session ones resolve the
name from the stash instead ([../runtime/callback-data.md](../runtime/callback-data.md)).

A confirm cancels back to the screen it was raised from, one level below the list: the env confirms to
that env's detail, the session confirms to that **session's** detail. A confirmed session stop or clear
lands there too — re-listed, so the screen reflects the new state — unless the op removed the session,
which leaves the Sessions list as the only screen to return to.

The **body copy is part of the language, not boilerplate** — it names exactly what the action does, so
the operator is never surprised:

- `delete_confirm` enumerates what is removed (the pod, the env storage, the LB IP, the `.home` DNS)
  and states that **the shared home is kept**.
- `reset_confirm` names the whole blast radius and the outcome — it wipes the env's storage
  (`/work`, the persistent home folders, the services' data), rebuilds from the manifest and brings
  the env back up — and **deliberately omits** the shared-home line, because reset never touches the
  shared home and mentioning it would only add noise.
- `stop_confirm` gates the *graceful* stop: it tears the pod down, and the env can be started again.
- `kill_confirm` gates the *force*-kill; its copy is stronger and distinct, naming that the pod is
  **force-removed** to recover a stuck env. It stays generic across both of its callers
  ([button-rows.md](button-rows.md)).
- The session confirms name what is lost: a stop removes the session and its slot; a clear abandons
  the conversation and starts a fresh one with a new id.

### Confirm every create

In `/create`, **every** repo pick raises `repo_create_confirm` naming the exact `owner/Name`, and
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

### The needs-restart sync dialog

`sync_restart_dialog` is the one dialog with **three** choices rather than two. It states that a
restart is needed and what is changing — the controller's own `restartReason`, a class-level prose
clause spliced into the dialog's sentence and otherwise printed as it arrives, since the bot holds
no restart vocabulary of its own — then offers `Sync + restart`, `Sync only (no restart)`, and
`« Back` to abort. It is three single-button rows and is the deliberate exemption from the
single-row-limit rule in [button-rows.md](button-rows.md).

It is reached only by branching on the **problem type slug** `restart-required`, never on the 409
status — every other 409 from a sync is an ordinary refusal ([refusals.md](refusals.md)).

### The one destructive action with no confirm

The issues notification's `Clean up` runs the **env-level bulk** repo cleanup with no dialog in front
of it. That is a deliberate exception to the rule at the top of this page. A confirm earns its place by
naming what is about to happen — *which* env, *which* session — and a bulk action over copies the
controller has already established are unused has nothing equivalent to name.

A tap on an env whose copies are already gone is a `200` with the env unchanged, so it re-renders as
the terminal, button-less line rather than an error. A `409` — a copy whose on-disk location the
controller refuses to delete — renders inline through the refusal path.
