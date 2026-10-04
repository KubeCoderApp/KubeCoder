# The single send/edit path

`messaging.send_or_edit(bot, chat_id, rendered, message_id=None, *, disable_notification=False)` is
the **only** way anything leaves the bot for Telegram — handlers and the stream's renderer alike.
Do not add a second send path.

It takes a `RenderedMessage` (text, inline button rows, and an optional `ReplyKeyboardMarkup`), posts
or edits, and returns the message id. Everything goes out with `parse_mode=HTML` and link previews
disabled, on both branches.

## Edit in place, or send fresh

With a `message_id` it edits; without one it sends. Editing keeps the chat tidy: button navigation
and pushed state changes rewrite the card the operator is already looking at rather than stacking new
messages. A fresh send is for the cases with nothing to edit — a typed command, a broadcast, a
refusal, a placeholder.

The edit branch **always** passes `reply_markup`, even when there are no buttons: an empty keyboard
is what clears stale controls off a message (the terminal `deleted` line relies on it). It swallows
Telegram's benign `BadRequest: message is not modified` — re-rendering identical content is a no-op,
not an error — and re-raises everything else.

The returned id is what lets a flow track a **fresh-sent** result card so later state frames edit
it: the typed rename's env card does this.

## Exactly one `reply_markup`, and only on a fresh send

Telegram permits one `reply_markup` per message, so a fresh send attaches exactly one of: the
`reply_keyboard` when the `RenderedMessage` carries one, else an `InlineKeyboardMarkup` built from
its rows, else nothing. **The reply keyboard wins**, which is why the three producers that set it —
`intro()`, `renaming_placeholder()`, `searching_placeholder()` — carry no inline buttons: one added
there would be silently dropped.

The edit branch never attaches a reply keyboard. A reply keyboard is invalid on `editMessageText`,
and it does not need re-sending anyway — it is chat-level state that persists once shown.

Stronger, and the constraint that shapes the typed-input flows: a message that was *sent* carrying a
reply keyboard **cannot be edited at all**. Telegram answers `BadRequest: Message can't be edited`.
So a bar-carrying message id must never be handed back here. See
[../ux/typed-input.md](../ux/typed-input.md).

## Loudness

`disable_notification` is **default-loud** and applies only to the fresh send — an edit never
notifies, so the flag is ignored there. The UI chat's writer (`handlers._write`) sets it on every
fresh send it makes, the view and the keyboard carrier alike; an alert keeps the default and is loud
([event-rendering.md](event-rendering.md), D107).
