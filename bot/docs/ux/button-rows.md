# Inline button-row shaping

How inline-keyboard rows are laid out. There is **no generic row-builder or runtime guard** — rows
are assembled per case as literal `list[list[InlineKeyboardButton]]`, and the shaping below is a
convention **enforced by tests**, not by code. The primitives are `button()` (a callback button),
`url_button()` (an `http(s)` link button), and `cb()` / `cb2()` (compact callback data, ≤64 bytes
enforced at construction — single-arg `<verb>:<arg>`, and the two-argument `<verb>:<envtok>:<index>`
token-addressed form for env sub-items, D146); see [conventions.md](../conventions.md) for the
dispatcher side of that.

## The env-detail keyboards

`_detail_buttons(env)` (`render.py`) returns one keyboard per env status. Every non-`deleting` status
carries a **Rename** control (the display name is metadata, editable whether the env is running or
stopped — slice 052, BT-01); the others trade buttons for the env's recoverability:

| Status                  | Rows                                                          |
| ----------------------- | ------------------------------------------------------------ |
| running                 | `[tunnel, Sessions]` / `[Stop, Delete]` / `[Sync, Rename]` / `[« Back]` |
| stopped                 | `[Start, Delete]` / `[Reset, Rename]` / `[« Back]`           |
| error                   | `[Retry, Kill]` / `[Delete, Rename]` / `[« Back]`            |
| stopping                | `[Kill, Rename]` / `[« Back]` (no Delete)                    |
| deleting                | `[Delete, « Back]` (no Rename)                               |
| provisioning / starting | `[Kill, Delete]` / `[Rename, « Back]`                        |

The tunnel control is dynamic — see [tunnel.md](tunnel.md). **Kill** (force-remove the pod) is the
recovery control, and it is offered on two kinds of env. A *stuck* one: the transient states all keep
an escape hatch so a stuck env stays recoverable from the bot (acceptance BT-01, slice 023) — a
`stopping` env offers Kill but not Delete (deleting mid-stop is a needless race, BT-05); a `deleting`
env offers Delete (re-trigger teardown) but no Kill (the controller 409s a Kill while a delete is in
flight) and **no Rename** (a deleting env is on its way out). And an *errored* one (slice 095): Reset —
the repair for the wrecked checkout that typically caused the error — is refused unless the env is
`stopped`, so an `error` env offers Kill as its route there. The controller takes a Kill from any env
that is not being deleted: it sets the env's desired op to *stop* and force-removes the pod, and under
that op the env reads `stopped` as soon as the pod is gone — the recorded error does not hold it back.
A bring-up that failed left no pod behind, so the Kill lands such an env on `stopped` at once; an env
that errored on a *dead* pod (a `Failed` phase — an eviction, say) passes briefly through `stopping`
while the force-deleted pod goes away. Either way it reaches `stopped`, where Reset is offered and
clears the error. Delete and Kill always route
through their confirm dialogs, never an immediate action. Rename opens a free-text capture prompt — see
[confirmations.md](confirmations.md).

## The two shaping rules

1. **At most one single-button row.** No env-detail keyboard may hold more than one row containing a
   single button. A control that would otherwise stand alone is paired with another on a two-button
   row instead — which is why `deleting` is `[Delete, « Back]` on one row rather than two lone rows.
   (Acceptance BT-06/BT-01, slice 030; pinned by
   `test_no_detail_keyboard_has_more_than_one_single_button_row` in `test_render.py`, which iterates
   every status.)

2. **Back pairs with the bottom row where it can.** The back control rides the bottom row beside
   another control whenever the keyboard's non-back controls come in an **odd** count, and otherwise
   takes a lone bottom row. So `provisioning` / `starting` (three controls: Kill, Delete, Rename) pair
   Rename with the back control (`[Rename, « Back]`), while `running`, `stopped`, `stopping` and —
   since it gained Kill, making four (slice 095) — `error` leave the back control on a lone bottom row
   (the single allowed single-button row per rule 1).

   The rules fix the row *shape*, not which buttons pair up: `error` is `[Retry, Kill]` /
   `[Delete, Rename]` because that groups the two recovery controls above the two housekeeping ones —
   a choice, not a derivation.

This single-row-limit invariant is asserted **only for env-detail keyboards**. The needs-restart sync
dialog (`sync_restart_dialog`, [confirmations.md](confirmations.md)) is three single-button rows by
design and is exempt; the test scopes itself accordingly.

## No Refresh on env-detail

The detail view carries **no manual Refresh button** (acceptance BT-02, slice 013): it is
push-updated in place from surface-② lifecycle events (see [conventions.md](../conventions.md)), so a
Refresh would be redundant chrome.

## The other keyboards

- **Env list** (`env_list`): one button per env, labelled `{icon} {env_id} · {status}`, then a
  trailing `[Create]` row.
- **Sessions view** (`sessions_view`): one `[Stop {name}, Clear {name}]` row per live session, then
  `[Start new, Refresh]`, then `[« Back]`. The Stop/Clear controls are `<envtok>:<index>`-addressed
  against the list's per-chat stash (the env id is out of the `callback_data`, D146); Start new /
  Refresh / « Back are env-id-inline single-arg verbs.
- **Rename prompt** (`rename_prompt`): the free-text capture prompt opened by the Rename control,
  edited in place onto the env-detail message — one two-button row `[Clear, « Back]` (slice 052). It is
  a *capture*, not a `Yes, …` confirm, so it carries no affirmative button; the operator's typed text
  is the input, and Clear renames to an empty name (reset to the env id). The `« Back` routes to that
  env's detail. Like the sync dialog it is not an env-detail keyboard, so the single-button-row
  invariant does not apply (it has zero lone rows anyway).
- **Launch-folder picker** (`launch_cwd_picker`): shown when Start-new has candidate folders — one
  single-button row per candidate (labelled with the candidate's `/work`-relative path,
  `<envtok>:<index>`-addressed against the picker's per-chat stash, D146), then `[« Back]` (→ the
  Sessions list). Like the sync dialog it is not an env-detail keyboard, so the single-button-row
  invariant does not apply.
- **Issues notification** (`issues_notification`, slice 058 re-shaped by D165): the standalone
  notification posted when an env starts with a repo cleanup pending — **one single-button row**,
  `Clean up`, and nothing else. The action is the env-level bulk cleanup, so the button is a plain
  single-arg `cln:<envId>` with the env id inline; there is no index to address and no per-chat
  stash behind it (which is why D146 no longer names this flow). It is a fresh, untracked broadcast
  and not an env-detail keyboard, so the single-button-row invariant does not apply. It carries
  **no env-nav button** — that would re-track the env-detail card onto the notification and orphan
  the real one — and once nothing is pending it re-renders to a terminal, button-less line. There
  is no confirm dialog behind it; see [confirmations.md](confirmations.md) for why.
- **The action bar** (`action_keyboard`) is a **`ReplyKeyboardMarkup`**, not an inline keyboard — a
  single row `[Create] [Envs] [Capacity]` shown in the compose area, persistent across messages
  (`is_persistent` + `resize_keyboard`). Being a reply keyboard, it is **exempt from the inline
  single-button-row invariant** above (those rules are asserted only for inline env-detail keyboards),
  and it is the entry surface — see [navigation.md](navigation.md). It carries no `« Back` (it is the
  always-available top level) and no Help.

## Minimal emoji on buttons

The only glyphs allowed on a button are the per-status status icons (see
[status-formatting.md](status-formatting.md)) and the `«` in the back control; every other label is
plain text (acceptance BT-06, slice 013; pinned by the glyph allow-list in `test_render.py`). Buttons
read as words, not icon soup. The rule **extends to the reply-keyboard action-bar labels** (Create /
Envs / Capacity — plain words, no emoji; pinned alongside the inline labels in `test_render.py`).
