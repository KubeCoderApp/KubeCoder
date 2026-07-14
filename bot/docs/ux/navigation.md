# Navigation & the back control

How the operator moves through the bot, and the one control that takes them back. The bot is a
**click-first menu adapter** (D040): it holds no env state, and almost every action is a tap on a
button rather than a typed command with arguments.

## The click-first model

Commands are **parameterless**. Tapping a command (or its inline button) replies with the next set
of tappable options rather than acting directly — `/create` opens the repo picker, `/ls` lists the
envs as buttons, and the per-env actions (Stop, Start, Delete, …) live as buttons on that env's
**detail** view, never as top-level commands you have to type an env id into. This keeps the whole
surface usable from a phone with thumbs: the operator never has to remember or type an argument.

Two navigation fallbacks reinforce it (`handlers.py`): any **idle text** the bot doesn't recognise
(other than an action-bar label) re-dumps the intro, and **`/start` is equivalent to `/help`** — both
return to the intro and exit any in-progress workflow (e.g. a half-finished `/create`). And the
persistent action bar (below) is always one tap away. A user can always get un-stuck.

The one place the bot accepts **typed free text** as input — besides the `/create` fuzzy search — is
the **rename capture**: the Rename control on an env's detail opens a prompt (`rename_prompt`), and the
next text message the operator sends becomes the new display name (slice 052). It is the `AWAITING_NAME`
state of the **single** create+rename `ConversationHandler` (slice 072 folded the former two
conversations into one — see [conventions.md](../conventions.md)) and coexists with `/create` and the
reply-keyboard routing: a `Create` / `Envs` / `Capacity` tap mid-rename is never captured as a name (a
`Create` tap ends the rename and enters create as a plain reentry of the same conversation; `Envs` /
`Capacity` abandon it and run that hub action), and a typed name is never mis-routed into `/create`. The
Rename prompt's **Clear** control renames to an empty name, resetting the env back to its `env_id`. When
a rename completes, the detail card is edited in place and the persistent action bar is re-surfaced via
a separate fresh message so it is never dead until the next message (slice 072, #112).

## The entry surface

The entry surface is a **persistent reply-keyboard action bar** plus the intro guidance text:

- **The action bar** — `action_keyboard()` (`render.py`) builds a `ReplyKeyboardMarkup` of one row,
  three plain-text buttons in order: **Create**, **Envs**, **Capacity** — no emoji (the minimal-emoji
  rule; see [button-rows.md](button-rows.md)) and **no Help button** (`/start` / `/help` stay typed
  commands). It is `is_persistent=True` + `resize_keyboard=True`, so once shown it stays for the chat
  and is the primary way to act. A reply keyboard can only ride a **fresh send** with no inline
  keyboard, so the **intro is its sole carrier** (`messaging.send_or_edit` attaches it only on the
  fresh-send path); it first appears on the first intro-producing send (`/start`, `/help`, idle text)
  and persists thereafter. Each tap drives the same hub action as the command of that name — Create →
  the `/create` flow, Envs → `/ls`, Capacity → `/capacity` — and the taps fire even **mid-`/create`**
  (Envs/Capacity abandon the half-finished create and run the hub action; Create re-enters it), routed
  by dedicated label handlers so they are never swallowed by the fuzzy-search step. (A repo literally
  named `Create`/`Envs`/`Capacity` is unsearchable mid-create — action-bar taps win; an accepted
  edge.)
- **The intro** — `intro()` (`render.py`) is now **guidance text only**, no inline action buttons; it
  states the action bar is primary while the typed slash commands still work. It carries the action
  bar's reply keyboard.
- **The manual link** — the intro's last line points at the operator manual (`MANUAL_URL`,
  `render.py` — the literal `https://kubecoder.home/help/`, the same address `kc`'s help footer
  carries). `Settings` (`config.py`) has no key for the manual's origin, so it is a render-layer
  constant, not config. It is an **HTML anchor in the text**, deliberately **not** a `url_button()`,
  and must stay one: Telegram permits one `reply_markup` per message, and `messaging.send_or_edit`
  attaches the `reply_keyboard` when it is set and only *otherwise* builds an inline keyboard from
  `buttons` — so an inline button added to the intro would be **silently dropped**, and the reply
  keyboard the intro sets is what would survive. The anchor keeps both: one message, action bar
  intact, link still tappable. It sprouts no preview card — `send_or_edit` passes
  `LinkPreviewOptions(is_disabled=True)` on both the send and the edit path.

There is **no native slash-command menu** — `set_my_commands` is not called at startup, and the
lifespan **clears** any stale `/`-menu a prior build may have left with `delete_my_commands`
(idempotent, safe on every boot — R8). It also sets the bot's profile **description** + **short
description** (`set_my_description` / `set_my_short_description`, the empty-chat "What can this bot
do?" blurb and the profile About line); all three are cosmetic and a failure setting them is
non-fatal (logged, never blocks boot).

## The back control — `« Back` (D094)

Every back/cancel control renders the **word** `« Back` (a `«` chevron, a space, then `Back`) —
never a bare `«` glyph. A lone chevron is a guessable-but-unlabelled affordance; one labelled
standard makes the control unambiguous and identical across every view, so the operator learns it
once. (Pinned by the back-label tests in `test_render.py`; acceptance BT-04, slice 031.)

It is implemented as a **label-only** standard: the shared `_BACK` constant (`render.py`) carries the
label and routes to the env list (`cb(CB_MENU, "ls")`); the confirm dialogs and sub-views reuse the
same `« Back` label but point at a different target. Where the back control goes depends on the view:

| View                              | `« Back` routes to        |
| --------------------------------- | ------------------------- |
| Env detail (the shared `_BACK`)   | the env list              |
| Repo picker / capacity / help     | the intro (`m:help`)      |
| Repo-create confirm               | the matches list (`rbk`)  |
| Delete / reset / stop / kill confirm | that env's detail      |
| Rename prompt                     | that env's detail         |
| Sessions list + session confirms  | that env's detail         |
| Launch-folder picker              | the Sessions list         |
| Sync dialog / sync result         | that env's detail         |
| Dead-weight delete confirm        | the notification (re-render) |

The back control is always the **last** button in a keyboard, and rides the bottom row beside another
control rather than sitting alone wherever a view allows it — see [button-rows.md](button-rows.md) for
the row-shaping rules that govern its placement.

The `m:help` back-target (repo picker / capacity → intro) **edits** the tapped message into the intro
in place. An edit cannot carry a reply keyboard, so it does not re-send the action bar — it relies on
the keyboard already being persistent in the chat. No view is stranded: the action bar is always
available to act from.
