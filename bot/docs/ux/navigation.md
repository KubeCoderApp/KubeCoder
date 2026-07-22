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
Rename prompt's **Clear** control renames to an empty name, resetting the env back to its `env_id`.

## Typed input: placeholder-then-fresh-send (D173)

The bot has exactly **two** flows that read typed operator text — the rename capture
(`rename_capture` → `_do_rename`) and the `/create` fuzzy search (`search_repos`). Both render by
the same three-step shape:

1. **Fresh-send a placeholder** (`render.renaming_placeholder()` / `render.searching_placeholder()`)
   **before** the controller call. It carries the reply keyboard and **no** inline buttons.
2. **Call the controller.**
3. **Fresh-send the result as a new message below the placeholder** — the refreshed env card, or
   the matches picker — carrying the result's inline keyboard. The placeholder is **left in
   place**; a refusal fresh-sends below it the same way.

The placeholder's fresh send buys two things. The bar is back the instant the operator hits send: a
reply keyboard can only ride a fresh send, and it is **chat-level** state (`is_persistent=True`),
so it survives everything sent after it. And the result lands **below** the operator's typed
message instead of in a card that has scrolled above it.

The result must be a **separate message**, twice over. A message sent carrying a reply keyboard
cannot be edited at all — Telegram rejects `editMessageText` on it with `BadRequest: Message can't
be edited` (#301, the live failure that broke the search). And Telegram permits one `reply_markup`
per message, so the result's inline keyboard could not share a message with the bar anyway. The
same one-`reply_markup` rule is why the placeholder carries no inline buttons: `send_or_edit`
prefers the reply keyboard, so an inline button there would be silently dropped.

This is **typed-input-only**. A button flow already has the tapped card on screen to edit in place,
so it gets no placeholder — including the rename prompt's own **Clear** control, which is a tap that
routes into the same `_do_rename` (hence its `typed` flag). This replaces the earlier workaround
(slice 072, R11 / #112), a standalone "Use the action bar below." message posted after a rename;
`render.action_bar()` is deleted.

## Retiring a spent prompt: consume vs. keep navigation (D173)

A prompt or dialog whose flow has ended must never be left holding a control that is dead or
harmful. What replaces it turns on one question: **did the live view move to a different message?**
Nothing is deleted either way — the bot has no delete path.

| Flow | Spent message | Becomes | Live view moved? |
| --- | --- | --- | --- |
| Typed rename (success) | the rename prompt | `render.renamed_line()` — button-less | **Yes** — the card is a NEW message sent below |
| Sync + restart | the tapped sync dialog | `render.sync_outcomes_report()` — button-less | **Yes** — the card is re-sent below |
| Typed rename (terminal refusal) | the rename prompt | `render.rename_not_applied()` — keeps `« Back` | **No** — no card was created |

**When the view moved, the old message is *consumed*: button-less.** That closes two concrete holes
rather than being tidiness. A surviving **`Clear`** is a *dead* control: `renclr:` is registered only
in the conversation's `AWAITING_NAME` state, so after `ConversationHandler.END` it falls through to
the catch-all `CallbackQueryHandler`, whose `_dispatch_callback` has no `renclr` branch — it acks and
does nothing. A surviving **`« Back`** is worse than dead: `e:<env_id>` falls to that same catch-all →
`_show_env`, which calls `track_message`, and tracking is **latest-wins per chat** (`state.py`) — so
one tap re-points every subsequent lifecycle edit at the stale message *above* the live card,
re-creating the stale-ordering bug the pattern exists to fix. A message with no buttons has neither
problem by construction. Handled by `_consume` (`handlers.py`).

**When the view did *not* move, stripping the navigation would be a regression, not a fix.** On a
terminal rename refusal no env card is created and no tracking moves, so the prompt is still the
env's only and still-tracked message. Only its `Clear` is dead; its `« Back` re-tracks the id it
already holds — a no-op — and re-renders the detail, i.e. it is a working recovery control. Consuming
it button-less would trade one dead button for a dead end with no route back to the env. So that path
retires the `Clear` and keeps the `« Back` (`_retire_prompt`, deliberately not `_consume`). Retiring
in place also avoids re-rendering the env detail into the prompt, which would need a second
`get_environment` — and the refusals reaching that path include `controller-unreachable` and 5xx,
precisely the cases where the re-GET also fails, raising *after* the refusal has rendered and dumping
a spurious "Something went wrong" over the real reason.

The **name-conflict** refusal is a third case: it stays in `AWAITING_NAME`, so the prompt is still
*live*, not spent, and is left untouched entirely — the operator's next typed name is a retry driven
from it, and that retry sends its own placeholder.

### Move the tracking before you consume

The order is load-bearing, not stylistic. A consume is a full Telegram round-trip, and surface-②
events interleave with it: the `/callbacks` sink dispatches them with `background.add_task`
(`app.py`) onto the same loop, and `EventRenderer._render_event` edits whatever
`state.messages_for()` returns. So **while the spent message is still the tracked one, an event
edits it** — and if that lands *after* the consume, it turns the message back into a full env card,
leaving two live cards with the stale upper one carrying the very `« Back` that re-captures the
tracking.

Both flows therefore move the tracking to the new message *before* retiring the old one —
`_sync_restart` sends and tracks the card, then consumes the dialog; `_do_rename` sends and tracks
the card, then consumes the prompt. That makes the consume the guaranteed **last** write to the
spent message, which is what makes the race genuinely self-correcting: an event absorbed while the
card send is in flight is simply overwritten, and the transient is a status the operator was about
to see anyway. `_sync_restart` is where this bites hardest — it restarts the pod, so lifecycle
events are *guaranteed* to be in flight. Pinned by the two `_interleave_event` tests in
`test_dispatcher.py`, which deliver an event from inside the in-flight request.

## The entry surface

The entry surface is a **persistent reply-keyboard action bar** plus the intro guidance text:

- **The action bar** — `action_keyboard()` (`render.py`) builds a `ReplyKeyboardMarkup` of one row,
  three plain-text buttons in order: **Create**, **Envs**, **Capacity** — no emoji (the minimal-emoji
  rule; see [button-rows.md](button-rows.md)) and **no Help button** (`/start` / `/help` stay typed
  commands). It is `is_persistent=True` + `resize_keyboard=True`, so once shown it stays for the chat
  and is the primary way to act. A reply keyboard can only ride a **fresh send** with no inline
  keyboard (`messaging.send_or_edit` attaches it only on the fresh-send path), which is why it has
  exactly three carriers: the **intro** and the two **typed-input placeholders** above. It first
  appears on the first such send (`/start`, `/help`, idle text) and persists thereafter, and the
  placeholders are what bring it back after a flow that could only edit. Each tap drives the same
  hub action as the command of that name — Create →
  the `/create` flow, Envs → `/ls`, Capacity → `/capacity` — and the taps fire even **mid-`/create`**
  (Envs/Capacity abandon the half-finished create and run the hub action; Create re-enters it), routed
  by dedicated label handlers so they are never swallowed by the fuzzy-search step. (A repo literally
  named `Create`/`Envs`/`Capacity` is unsearchable mid-create — action-bar taps win; an accepted
  edge.)
- **The intro** — `intro()` (`render.py`) is **guidance text only**, no inline action buttons; it
  carries the action bar's reply keyboard. Its copy is a friendly **introduction**, not a command
  reference (slice 085): it says what KubeCoder is, names the three action-bar buttons as the
  primary way to act, and points at `/help` for getting back to this screen. It enumerates no other
  typed commands and never mentions `/start`. That is deliberate — the same view is what any
  unrecognised text gets back (`idle_text`, `handlers.py`), so it is read most often by an operator
  who typed something the bot did not expect, and that operator needs an entry point rather than a
  syntax list.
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
| Repo-create confirm               | the picker it came from (`rbk`) |
| Delete / reset / stop / kill confirm | that env's detail      |
| Rename prompt                     | that env's detail         |
| Retired rename prompt (terminal refusal) | that env's detail  |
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
