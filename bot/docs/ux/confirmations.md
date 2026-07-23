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
| Create an env (any repo pick)  | `Yes, create`    | `repo_create_confirm`   |

The **body copy** is part of the language, not boilerplate: it names exactly what the action does so
the operator is not surprised. `delete_confirm` enumerates what is removed (pod, env storage, LB IP,
`.home` DNS) and states that **the shared home is kept**. `reset_confirm` names both consequences —
it wipes `/work` and rebuilds from the manifest, then brings the env back up — and **deliberately
omits** the shared-home line, because reset never touches the shared home and naming it would only add
noise (pinned in `test_render.py`).

`stop_confirm` and `kill_confirm` are the two env-lifecycle confirms added in slice 051 (#25/#29).
`stop_confirm` gates the **graceful** Stop on a `running` env and names that it tears the pod down but
the env can be started again. `kill_confirm` gates the **force-kill**: its copy is stronger and
distinct — it names that the pod is **force-removed**. It is raised by the Kill control, which the bot
offers on the transitional states (`stopping`/`starting`/`provisioning`) in place of Stop, and — since
slice 095 — on `error`, where Kill is an errored env's route back to `stopped` and hence to Reset (see
[button-rows.md](button-rows.md)). The copy is deliberately generic across both callers. Kill is kept
off `deleting` (where the controller would `409`), so the bot never offers it where it would be
refused.

### Confirm every create (D076, recents half overruled in slice 085)

In `/create`, **every** repo pick raises `repo_create_confirm` naming the exact `owner/Name`, and
creates only on explicit confirm — from the **recents** list and from a **typed fuzzy search** alike,
and **even for a single match**. `pick_repo` (`handlers.py`) does not branch on where the candidate
came from: it renders the confirm and stays in `AWAITING_REPO` so the `rok:` affirmative resolves.

D076 originally split this: a fuzzy hit was a guess and was confirmed, while a repo tapped from
recents was "an explicit selection, not a guess", so it created on one tap. **Slice 085 overruled
that half deliberately** (§4, card #57) — this is not drift. The surviving rationale is the stronger
half: the gate is a thin UI guard in front of a **heavyweight** action reached by a **single tap**,
and that is true of the recents list as much as of a search. A misfire costs a whole environment
build; naming the exact `owner/Name` is the last chance to notice one. (Acceptance BT-01..03, slice
010; CT-14, slice 085.)

Backing out of the confirm returns to the picker the operator came from — recents or matches — which
is why the picker's **title** is stashed in `chat_data` alongside the candidate list rather than
re-derived from the search query: a recents pick has no query, and re-deriving one would render an
empty `Matches for “”`. `confirm_back` re-renders from the persisted candidates with **no new
controller call**; see [navigation.md](navigation.md).

The candidate list is a **per-render generation** stash keyed by a fresh token that the confirm's
`rok:<gentoken>:<index>` (and `rbk:<gentoken>`) carries (D146; see
[conventions.md](../conventions.md)). A confirm left on screen after a **new** picker render
therefore carries a superseded token: tapping its `Yes, create` **misses** its generation and
degrades to a create restart, rather than resolving its old index against the rewritten list and
creating the wrong repo (#269). The happy path is unchanged — the confirm currently on screen creates
exactly the `owner/Name` it shows.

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

### The proactive issues notification (slice 058, re-shaped by D165)

When an env **starts via the controller** and its snapshot has a repo cleanup pending
(`cleanupPending`), the bot posts a **standalone notification** — a fresh, untracked broadcast
(`issues_notification`, driven from `events.py` on the `environment.started` event), distinct from
the tracked env-detail card so it never re-tracks or orphans it. Nothing pending → no notification,
and it fires on `started` only (not the handler `/start` response, which would double-fire).

The **trigger** is what slice 058 established; the **shape** is not. The message body is the env's
display label over the *same generic issues renderer the env card uses* (D165) — there is no
per-mechanism copy here, so an issue's own prose is the operator's only route to what is wrong and
what to do about it. And it carries exactly **one** control, `Clean up` (`CB_CLEANUP`), which runs
the **env-level bulk** cleanup: the controller re-detects the copies and removes every one it
reports, so there is nothing for the operator to select.

**It is the one destructive action with no confirm dialog** — a deliberate exception to the rule at
the top of this page, settled with the operator when the per-copy tree was retired ("one Clean up
button"). What the confirm used to buy was naming *which* copy was about to go; a bulk action over
copies the controller has already established are unused has nothing equivalent to name.

Because the action is env-level, the `Clean up` button carries the **env id inline** like any other
single-arg verb — no index, no per-chat stash, and so no way for a stale tap to resolve to another
env (which is why D146's dead-weight clause went with the tree). A tap on an env whose copies are
already gone is a `200` with the env unchanged, so it renders as the terminal, button-less line
rather than an error; a `409` (a copy whose on-disk location the controller refuses to delete)
renders inline via the refusal path below.

### The rename capture (not a confirm)

Rename is **not** a confirm either — it is a **free-text capture** (slice 052). The Rename control on
an env's detail opens `rename_prompt` (a `Clear` control + `« Back`, no `Yes, …` button), and the next
text message the operator sends becomes the new display name; the bot calls the rename endpoint and
renders the refreshed detail. **Clear** renames to an empty name, which the controller treats as a
reset back to the `env_id`. Setting a name is non-destructive, so there is nothing to gate — the
prompt is a capture step, like the launch-folder picker is a selection step.

Where that refreshed detail lands differs by how the rename was asked for, and the prompt does not
survive the typed path (D173):

- **Typed** — the detail is fresh-sent as a new message below the flow's own placeholder (which
  is left in place), **below** the operator's typed name, and the prompt above is **consumed**
  into a button-less `Renamed to …` line.
- **Tapped** (`Clear`) — no placeholder; the prompt message the operator tapped is edited in place
  into the detail, and stays the tracked message. Nothing is superseded, so nothing is consumed.

The capture, the placeholder-then-fresh-send shape, why a consumed message must carry no buttons,
and its coexistence with `/create` all live in [navigation.md](navigation.md).

## Synchronous refusals (R6)

When the controller refuses an action synchronously — admission `409`, namespace `403`, validation
`422` — the bot renders the `problem+json` body **inline as a fresh message** (`refusal()` in
`render.py`, posted by `_refuse` in `handlers.py`), so the originating menu or detail message stays
put and the operator can read the reason and retry from where they were. The two **typed-input**
flows (D173) are no different: their refusal also fresh-sends via `_refuse`, below the placeholder,
which is left in place.

The copy is operator-facing:
the problem title and detail, plus, for an `admission-blocked` capacity refusal, a concrete
`Node X is at capacity (running/cap). Stop or delete an env, then try again.`

With one exception: an **`internal`** problem's `detail` is never rendered (slice 085). Every other
type's detail is copy written for the operator; `internal` is what the controller raises when
something broke *inside* it, and that detail describes the failure — an upstream client's error
repr, say — not anything the operator can act on. So an `internal` refusal shows the controller's
curated title plus the same generic retry line `something_went_wrong()` uses, and nothing else. The
controller withholds the text at the source too (its `internal` refusals carry a title and no
detail, the raw text going to its log), but the suppression here is keyed on the **type**, so it
holds for whatever an `internal` problem carries next; a type `refusal()` has no case for keeps
rendering its detail.

This is only the **synchronous-refusal** path, and the bound is worth stating precisely, because
the other path is *not* clean. The env card renders whatever the env snapshot's `issues` carry —
`env_detail` (`render.py`) prints each entry's title and detail, clamped to `_ISSUE_TITLE_BUDGET`
(120) and `_ISSUE_DETAIL_BUDGET` (400) — and the controller's `error`-severity producers are not
uniform. Some are curated: `departure_error()` (`departure.py`) is operator prose end to end, and
`upgrade_roll.py` embeds only a deliberately reduced, `CAUSE_CAP`-capped slice of the failure
(`_cause()`, status + reason, everything else collapsed) inside curated prose. But
`environment_service.py`'s `_record_error` is called with a bare `str(exc)` as the detail for an
invalid `config.yaml`, a failed bring-up and a failed teardown alike — the raw exception text,
verbatim. So the leak class the refusal path just closed is **still open on the env card**, merely
clipped (at 400 chars since D165, 600 before it). Slice 085 scoped those paths out deliberately;
this is a known gap, not a closed one, and a reader auditing the leak should not read the paragraph
above as an all-clear for the card. It is tracked in Triage (card 268).

A second special-cased refusal is the rename **`409 name-conflict`** (slice 052, BT-09): when the
chosen display name is already used by another environment, `refusal()` appends a concrete
`That name is already used by another environment — try a different one.` line alongside the
controller's problem detail (mirroring the `admission-blocked` case). It is distinct from the generic
`409 conflict` the controller returns while an env is deleting. Because it is a try-again situation,
the rename flow **stays in its capture state**: the refusal renders, the rename prompt stays on screen
— deliberately **not** consumed, because its controls are still live — and the operator's next typed
name is a retry (which sends its own placeholder), no need to re-tap Rename. Every other rename refusal
(`404`, `422`, the deleting `409 conflict`) renders inline and **ends** the capture, which kills the
prompt's `Clear` — so those paths retire it into a `Rename not applied.` line that **keeps** the
prompt's `« Back`. They create no env card, so nothing supersedes the prompt and it stays the env's
tracked view: dropping its navigation too would strand the operator, and its `« Back` re-tracks the id
it already holds, which is a no-op rather than a hazard. That is the deliberate contrast with the
*consumed* (button-less) success path — the full rule is in [navigation.md](navigation.md) (D173).

The one exception that is *not* a refusal at all is the sync `409 restart-required`: instead of the
generic refusal it is special-cased to the in-place needs-restart dialog above, because it is a choice
to make, not an error to read.
