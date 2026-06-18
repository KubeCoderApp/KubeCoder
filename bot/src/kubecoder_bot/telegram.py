"""A thin async client over the slice of the Telegram Bot API the bot uses.

We deliberately do *not* pull in a full bot framework: the bot is a small async
FastAPI service (it already runs an event loop for the ``/callbacks`` sink), and a
hand-rolled client over ``httpx`` keeps the surface tiny and fully fakeable in tests
(inject an ``httpx.AsyncClient`` with a ``MockTransport``), matching the controller's
``WorkerClient``/``EventEmitter`` style.

Messages render as HTML (``parse_mode=HTML``); callers must HTML-escape any dynamic
text they interpolate (see :func:`kubecoder_bot.render.esc`). Inline keyboards are the
click surface — every actionable thing is a button carrying a compact ``callback_data``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from .config import DEFAULT_TELEGRAM_API_BASE

logger = logging.getLogger(__name__)

# Telegram caps inline-button callback_data at 64 bytes and getUpdates long-poll holds
# the connection open server-side; give the client a little more than the poll timeout.
CALLBACK_DATA_MAX = 64
LONG_POLL_TIMEOUT = 50
_HTTP_TIMEOUT = LONG_POLL_TIMEOUT + 10


@dataclass(frozen=True)
class Button:
    """One inline-keyboard button: a label and the compact callback_data it carries."""

    text: str
    data: str


class TelegramError(Exception):
    """A Telegram Bot API call returned ``ok: false`` (other than benign no-ops)."""


class TelegramClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str | None,
        *,
        api_base: str = DEFAULT_TELEGRAM_API_BASE,
    ) -> None:
        self._client = client
        self._base = f"{api_base.rstrip('/')}/bot{token}"

    @staticmethod
    def _reply_markup(buttons: list[list[Button]] | None) -> dict | None:
        if not buttons:
            return None
        return {
            "inline_keyboard": [
                [{"text": b.text, "callback_data": b.data} for b in row] for row in buttons
            ]
        }

    async def _call(self, method: str, payload: dict) -> dict:
        resp = await self._client.post(f"{self._base}/{method}", json=payload)
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'not ok')}")
        return body.get("result", {})

    async def send_message(
        self, chat_id: int, text: str, buttons: list[list[Button]] | None = None
    ) -> int:
        """Post a new message; return its message id (used to edit it in place later)."""
        payload: dict = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        markup = self._reply_markup(buttons)
        if markup is not None:
            payload["reply_markup"] = markup
        result = await self._call("sendMessage", payload)
        return int(result["message_id"])

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        buttons: list[list[Button]] | None = None,
    ) -> None:
        """Replace a message's text + keyboard in place.

        Re-rendering identical content (e.g. a tunnel refresh that hasn't changed) makes
        Telegram answer ``message is not modified`` — a benign no-op we swallow.
        """
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        markup = self._reply_markup(buttons)
        # Always send reply_markup so editing away buttons (e.g. on delete) actually clears
        # them; an absent key would leave the old keyboard in place.
        payload["reply_markup"] = markup or {"inline_keyboard": []}
        try:
            await self._call("editMessageText", payload)
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None
    ) -> None:
        """Acknowledge a button tap so Telegram stops the client-side spinner."""
        payload: dict = {"callback_query_id": callback_query_id}
        if text is not None:
            payload["text"] = text
        await self._call("answerCallbackQuery", payload)

    async def get_updates(
        self, offset: int | None = None, timeout: int = LONG_POLL_TIMEOUT
    ) -> list[dict]:
        """Long-poll for updates. ``offset`` acks everything below it (see the poller)."""
        payload: dict = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        return await self._call("getUpdates", payload)

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        """Register the native ``/`` command menu (the blue menu button)."""
        await self._call(
            "setMyCommands",
            {"commands": [{"command": c, "description": d} for c, d in commands]},
        )
