"""The single send/edit path to Telegram, shared by the update handlers and the surface-②
event renderer.

A :class:`~kubecoder_bot.render.RenderedMessage` carries text + button rows; here we wrap
the rows in an :class:`~telegram.InlineKeyboardMarkup` and post or edit. Editing a tracked
message in place (button-driven navigation, lifecycle events) keeps the chat tidy; a fresh
send is used when there is no message to edit (typed commands, broadcasts).

A fresh send carries **exactly one** of {a persistent reply keyboard, an inline keyboard,
nothing}: a ``RenderedMessage`` that sets ``reply_keyboard`` (the intro and the two typed-input
placeholders) attaches that :class:`~telegram.ReplyKeyboardMarkup`; otherwise its button rows
wrap in an :class:`~telegram.InlineKeyboardMarkup`. A reply keyboard is **invalid** on
``editMessageText``, so the edit path never attaches one — it always passes only the inline
keyboard (relying on the keyboard already being persistent in the chat). Stronger: a message
that was *sent* carrying a reply keyboard cannot be edited at all — Telegram rejects
``editMessageText`` on it with ``BadRequest: Message can't be edited`` (#301) — so a
bar-carrying message must never be passed back here as ``message_id``; the typed-input flows
fresh-send their result below the placeholder instead (D173).

The returned message id is what lets a flow track a fresh-sent result card (the typed rename's
env card, the sync-with-restart's re-sent card) so later lifecycle events edit it in place.
"""

from __future__ import annotations

from telegram import Bot, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest

from .render import RenderedMessage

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
    """Edit ``message_id`` in place when given (button navigation / lifecycle edits), else
    post a new message. Returns the message id. On edit we always pass ``reply_markup`` —
    an empty keyboard clears stale buttons (e.g. on delete); re-rendering identical content
    makes Telegram answer "message is not modified", a benign no-op we swallow.

    ``disable_notification`` is **default-loud** and applied **only on the fresh send** (BT-07):
    the lifecycle-broadcast path passes silent for every event but ``environment.error``; every
    handler-driven send keeps the default and stays loud. The edit path ignores it (edits never
    notify). A fresh send attaches a reply keyboard when the rendered message carries one (the
    intro, the typed-input placeholders), else its inline keyboard, else nothing — never both;
    the edit path never attaches a reply keyboard."""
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
