"""The single send/edit path to Telegram, shared by the update handlers and the surface-②
event renderer.

A :class:`~kubecoder_bot.render.RenderedMessage` carries text + button rows; here we wrap
the rows in an :class:`~telegram.InlineKeyboardMarkup` and post or edit. Editing a tracked
message in place (button-driven navigation, lifecycle events) keeps the chat tidy; a fresh
send is used when there is no message to edit (typed commands, broadcasts).
"""

from __future__ import annotations

from telegram import Bot, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest

from .render import RenderedMessage

# Port links and device-login URLs shouldn't sprout link previews.
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def send_or_edit(
    bot: Bot, chat_id: int, rendered: RenderedMessage, message_id: int | None = None
) -> int:
    """Edit ``message_id`` in place when given (button navigation / lifecycle edits), else
    post a new message. Returns the message id. On edit we always pass ``reply_markup`` —
    an empty keyboard clears stale buttons (e.g. on delete); re-rendering identical content
    makes Telegram answer "message is not modified", a benign no-op we swallow."""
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
    message = await bot.send_message(
        chat_id,
        rendered.text,
        parse_mode=ParseMode.HTML,
        link_preview_options=_NO_PREVIEW,
        reply_markup=InlineKeyboardMarkup(rendered.buttons) if rendered.buttons else None,
    )
    return message.message_id
