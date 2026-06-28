# Confirmations & refusals

How the bot gates destructive actions and how it shows the operator when the controller says no. Two
things share this doc because both are about the moment an action *doesn't just happen*: a confirm
dialog the operator must accept, or a refusal the operator has to read.

## Confirm dialogs

Anything destructive or expensive raises a confirm dialog before it acts. The affirmative button
follows the **`Yes, <verb>`** pattern, paired with `« Back` (which cancels by routing back to the env
detail — see [navigation.md](navigation.md)):

| Dialog                         | Affirmative      | Source (`render.py`)    |
| ------------------------------ | ---------------- | ----------------------- |
| Delete an env                  | `Yes, delete`    | `delete_confirm`        |
| Reset an env                   | `Yes, reset`     | `reset_confirm`         |
| Stop an env                    | `Yes, stop`      | `stop_confirm`          |
| Kill a stuck env               | `Yes, kill`      | `kill_confirm`          |
| Stop a session                 | `Yes, stop`      | `session_stop_confirm`  |
| Clear a session                | `Yes, clear`     | `session_clear_confirm` |
| Create from a fuzzy match      | `Yes, create`    | `repo_create_confirm`   |

The **body copy** is part of the language, not boilerplate: it names exactly what the action does so
the operator is not surprised. `delete_confirm` enumerates what is removed (pod, env storage, LB IP,
`.home` DNS) and states that **the shared home is kept**. `reset_confirm` names both consequences —
it wipes `/work` and rebuilds from the manifest, then brings the env back up — and **deliberately
omits** the shared-home line, because reset never touches the shared home and naming it would only add
noise (pinned in `test_render.py`).

`stop_confirm` and `kill_confirm` are the two env-lifecycle confirms added in slice 051 (#25/#29).
`stop_confirm` gates the **graceful** Stop on a `running` env and names that it tears the pod down but
the env can be started again. `kill_confirm` is the **escape hatch** offered in place of Stop on the
transitional states (`stopping`/`starting`/`provisioning`): its copy is stronger and distinct — it
names that the pod is **force-removed** to recover a stuck env. Kill is kept off `deleting` (where the
controller would `409`), so the bot never offers it where it would be refused.

### Confirm-on-fuzzy create (D076)

In `/create`, a repo that came from a **typed fuzzy search** raises `repo_create_confirm` naming the
exact `owner/Name`, and creates only on explicit confirm — **even for a single match**. A repo tapped
from the **recents** list is an explicit selection, not a guess, so it still creates on one tap. The
gate is a thin UI guard in front of a heavyweight action that was reached through a guess; it does not
slow down a deliberate pick. (Acceptance BT-01..03, slice 010.)

### The launch-folder picker on Start-new

Start-new is **not** gated by a confirm (starting a session is a non-destructive append), but it now
presents a **selection** step before it acts (D104, #34): tapping `Start new` fetches the env's
launch-folder candidates and, when there is **≥1**, renders `launch_cwd_picker` — one tappable row
per candidate `/work`-relative folder, plus `« Back` → the Sessions list — and starts the session in
the tapped folder. With **no** candidates it skips the picker and starts directly cwd-less, exactly as
before (no empty-picker dead-end). The picker is a choice, not a gate, so it carries no `Yes, …`
affirmative.

### The needs-restart sync dialog

`sync_restart_dialog` (`render.py`) is the one dialog with **three** choices, not two: it states that
a restart is needed and what is changing (the humanized manifest field classes), then offers
`Sync + restart`, `Sync only (no restart)`, and `« Back` (abort). It mirrors the delete-confirm
keyboard style but is three single-button rows — the only env keyboard exempt from the
single-row-limit rule in [button-rows.md](button-rows.md). (Acceptance BT-02, slice 006.)

## Synchronous refusals (R6)

When the controller refuses an action synchronously — admission `409`, namespace `403`, validation
`422` — the bot renders the `problem+json` body **inline as a fresh message** (`refusal()` in
`render.py`, posted by `_refuse` in `handlers.py`), so the originating menu or detail message stays
put and the operator can read the reason and retry from where they were. The copy is operator-facing:
the problem title and detail, plus, for an `admission-blocked` capacity refusal, a concrete
`Node X is at capacity (running/cap). Stop or delete an env, then try again.`

The one exception is the sync `409 restart-required`: instead of the generic refusal it is
special-cased to the in-place needs-restart dialog above, because it is a choice to make, not an
error to read.
