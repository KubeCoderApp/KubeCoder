# Inline button-row shaping

How inline-keyboard rows are laid out. There is **no generic row-builder or runtime guard** — rows
are assembled per case as literal `list[list[InlineKeyboardButton]]`, and the shaping below is a
convention **enforced by tests**, not by code. The primitives are `button()` (a callback button),
`url_button()` (an `http(s)` link button), and `cb()` / `cb2()` (compact `<verb>:<arg>` callback data,
≤64 bytes); see [conventions.md](../conventions.md) for the dispatcher side of that.

## The env-detail keyboards

`_detail_buttons(env)` (`render.py`) returns one keyboard per env status. The running keyboard is the
canonical three-row shape (acceptance BT-02, slice 023); the others trade buttons for the env's
recoverability:

| Status                  | Rows                                                  |
| ----------------------- | ---------------------------------------------------- |
| running                 | `[tunnel, Sessions]` / `[Stop, Delete]` / `[Sync, « Back]` |
| stopped                 | `[Start, Delete]` / `[Reset, « Back]`                |
| error                   | `[Retry, Delete]` / `[« Back]`                       |
| stopping                | `[Stop, « Back]` (no Delete)                         |
| deleting                | `[Delete, « Back]`                                   |
| provisioning / starting | `[Stop, Delete]` / `[« Back]`                        |

The tunnel control is dynamic — see [tunnel.md](tunnel.md). The transient states all keep an escape
hatch so a stuck env stays recoverable from the bot (acceptance BT-01, slice 023): a `stopping` env
offers Stop but not Delete (deleting mid-stop is a needless race, BT-05); a `deleting` env offers
Delete (re-trigger teardown) but not Stop (the controller 409s a Stop while a delete is in flight).
Delete always routes through the confirm dialog, never an immediate delete.

## The two shaping rules

1. **At most one single-button row.** No env-detail keyboard may hold more than one row containing a
   single button. A control that would otherwise stand alone is paired with the back control on a
   two-button bottom row instead — which is why `stopped` is `[Reset, « Back]` and never a lone
   `[Reset]` row, and `deleting` is `[Delete, « Back]` on one row. (Acceptance BT-06/BT-01, slice 030;
   pinned by `test_no_detail_keyboard_has_more_than_one_single_button_row` in `test_render.py`, which
   iterates every status.)

2. **Back pairs with the bottom row.** The back control rides the bottom row beside another control
   wherever one is available; only `error` / `provisioning` / `starting` — whose other controls come
   in an even count above — leave it on a row of its own.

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
  `[Start new, Refresh]`, then `[« Back]`.
- **Launch-folder picker** (`launch_cwd_picker`): shown when Start-new has candidate folders — one
  single-button row per candidate (labelled with the candidate's `/work`-relative path, addressed by
  its index), then `[« Back]` (→ the Sessions list). Like the sync dialog it is not an env-detail
  keyboard, so the single-button-row invariant does not apply.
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
