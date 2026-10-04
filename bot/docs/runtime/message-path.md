# The outbound path: send, edit, delete, alert

`messaging.py` is the **only** module that calls Telegram's message endpoints — handlers and the
stream's renderer alike. Do not add a second path. It has three functions:

- **`send_or_edit(bot, chat_id, rendered, message_id=None, *, disable_notification=False)`** posts or
  edits one `RenderedMessage` (text, inline button rows, and an optional `ReplyKeyboardMarkup`) and
  returns the message id. Everything goes out with `parse_mode=HTML` and link previews disabled, on
  both branches.
- **`delete_message(bot, chat_id, message_id)`** deletes a message the bot sent, best effort: a
  message already gone, or one past Telegram's 48-hour delete limit, is logged and left. It deletes
  two things: the live message a new one replaces, and the keyboard carrier once its view is sent
  ([live-message.md](live-message.md)).
- **`send_alert(bot, chat_ids, rendered, *, degraded=None)`** sends one alert fresh to every chat
  given, isolating each chat's failure and retrying a refused send with `degraded` per chat
  ([event-rendering.md](event-rendering.md)). It is built on `send_or_edit`'s fresh send.

`is_gone(exc)` reads a `BadRequest` as Telegram's answer that the message no longer exists — what
lets the live writer fall back to a fresh send.

## Edit in place, or send fresh

With a `message_id`, `send_or_edit` edits; without one it sends. An edit is how a UI chat stays at
one message: a tap and a stream repaint rewrite the live message the operator is already looking at.
A fresh send is for the cases with nothing of the operator's to edit — the answer to something the
operator sent, the keyboard carrier, an alert.

The edit branch **always** passes `reply_markup`, even when there are no buttons: an empty keyboard
is what clears stale controls off a message — an answered enrollment prompt, a cleanup alert with
nothing left to clean. It swallows Telegram's benign `BadRequest: message is not modified` —
re-rendering identical content is a no-op, not an error — and re-raises everything else.

## Exactly one `reply_markup`, and only on a fresh send

Telegram permits one `reply_markup` per message, so a fresh send attaches exactly one of: the
`reply_keyboard` when the `RenderedMessage` carries one, else an `InlineKeyboardMarkup` built from
its rows, else nothing. **The reply keyboard wins**, which is why its one producer,
`keyboard_carrier()`, carries no inline buttons: one added there would be silently dropped.

The edit branch never attaches a reply keyboard. A reply keyboard is invalid on `editMessageText`,
and it does not need re-sending anyway — it is chat-level state that persists once shown.

Stronger, and the constraint that shapes the live message: a message that was *sent* carrying a
reply keyboard **cannot be edited at all**. Telegram answers `BadRequest: Message can't be edited`.
So the bar rides a carrier message of its own, deleted once the view it precedes is sent, and the
live message never carries it ([../ux/navigation.md](../ux/navigation.md)).

## Loudness

`disable_notification` is **default-loud** and applies only to the fresh send — an edit never
notifies, so the flag is ignored there. The UI chat's writer (`handlers._write`) sets it on every
fresh send it makes, the view and the keyboard carrier alike; an alert keeps the default and is loud
([event-rendering.md](event-rendering.md), D107).
