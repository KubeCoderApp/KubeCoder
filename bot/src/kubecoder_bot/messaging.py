"""The single send/edit/delete path to Telegram, shared by the update handlers and the stream
renderer.

A :class:`~kubecoder_bot.render.RenderedMessage` carries text + button rows; here we wrap
the rows in an :class:`~telegram.InlineKeyboardMarkup` and post or edit. Editing the live
message in place (button-driven navigation, stream repaints) keeps the chat tidy; a fresh
send is used when there is no message to edit (typed input, alerts). :func:`send_alert` is
the one path an alert takes to the alerts chats, built on the same send. :func:`delete_message`
removes a message the bot sent, best effort.

A fresh send carries **exactly one** of {a persistent reply keyboard, an inline keyboard,
nothing}: a ``RenderedMessage`` that sets ``reply_keyboard`` (the keyboard carrier and the two
typed-input placeholders) attaches that :class:`~telegram.ReplyKeyboardMarkup`; otherwise its
button rows wrap in an :class:`~telegram.InlineKeyboardMarkup`. A reply keyboard is **invalid** on
``editMessageText``, so the edit path never attaches one — it always passes only the inline
keyboard (relying on the keyboard already being persistent in the chat). Stronger: a message
that was *sent* carrying a reply keyboard cannot be edited at all — Telegram rejects
``editMessageText`` on it with ``BadRequest: Message can't be edited`` (#301) — so a
bar-carrying message must never be passed back here as ``message_id``: the live message never
carries the keyboard, and the typed-input flows fresh-send their result below the placeholder
(D173).

The returned message id is what makes a fresh-sent result the chat's live message, so later
stream frames repaint it in place.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from telegram import Bot, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

from .render import RenderedMessage

logger = logging.getLogger(__name__)

# Port links and device-login URLs shouldn't sprout link previews.
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def send_or_edit(
    bot: Bot,
    chat_id: int,
    rendered: RenderedMessage,
    message_id: int | None = None,
    *,
    disable_notification: bool = False,
) -> int:
    """Edit ``message_id`` in place when given (button navigation / stream-driven edits), else
    post a new message. Returns the message id. On edit we always pass ``reply_markup`` —
    an empty keyboard clears stale buttons (e.g. on delete); re-rendering identical content
    makes Telegram answer "message is not modified", a benign no-op we swallow.

    ``disable_notification`` is **default-loud** and applied **only on the fresh send** (BT-07);
    the edit path ignores it (edits never notify). A fresh send attaches a reply keyboard when the
    rendered message carries one (the keyboard carrier, the typed-input placeholders), else its
    inline keyboard, else nothing — never both; the edit path never attaches a reply keyboard."""
    if message_id is not None:
        try:
            await bot.edit_message_text(
                rendered.text,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode=ParseMode.HTML,
                link_preview_options=_NO_PREVIEW,
                reply_markup=InlineKeyboardMarkup(rendered.buttons),
            )
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return message_id
            raise
        return message_id
    if rendered.reply_keyboard is not None:
        reply_markup = rendered.reply_keyboard
    elif rendered.buttons:
        reply_markup = InlineKeyboardMarkup(rendered.buttons)
    else:
        reply_markup = None
    message = await bot.send_message(
        chat_id,
        rendered.text,
        parse_mode=ParseMode.HTML,
        link_preview_options=_NO_PREVIEW,
        reply_markup=reply_markup,
        disable_notification=disable_notification,
    )
    return message.message_id


def is_gone(exc: BadRequest) -> bool:
    """Whether Telegram refused an edit or a delete because the message no longer exists."""
    return "not found" in str(exc).lower()


async def delete_message(bot: Bot, chat_id: int, message_id: int) -> None:
    """Delete a message the bot sent, best effort: a message already gone, or one past Telegram's
    48-hour delete limit, is logged and left."""
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramError:
        logger.info("could not delete message %s in chat %s", message_id, chat_id, exc_info=True)


async def send_alert(
    bot: Bot,
    chat_ids: Iterable[int],
    rendered: RenderedMessage,
    *,
    degraded: RenderedMessage | None = None,
) -> int:
    """Send an alert fresh and loud to every chat in ``chat_ids``, untracked, and return how many
    chats it reached. One chat's failure is logged and never blocks the rest.

    ``degraded`` is what a chat is sent instead when Telegram refuses ``rendered`` with a
    ``BadRequest`` — the agent notification's escaped, clamped fallback, whose verbatim HTML is the
    agent's and may not parse. The retry is per chat: a chat that took ``rendered`` never sees it.
    Without one, a refused send is that chat's failure like any other."""
    reached = 0
    for chat_id in chat_ids:
        try:
            try:
                await send_or_edit(bot, chat_id, rendered)
            except BadRequest:
                if degraded is None:
                    raise
                await send_or_edit(bot, chat_id, degraded)
            reached += 1
        except Exception:  # noqa: BLE001 — one chat failing must not block the rest
            logger.warning("failed to post alert to chat %s", chat_id, exc_info=True)
    return reached
