"""The Telegram long-poll loop (inbound updates).

We use ``getUpdates`` long-polling rather than a webhook: the bot pod isn't publicly
reachable, and long-polling needs only outbound access to ``api.telegram.org`` (the same
the homelab's other bot uses). ``offset`` acks everything below it, so a processed update
is never re-delivered. The loop is resilient — a transient Telegram/network error is
logged and retried with capped backoff; it stops cleanly when its task is cancelled
(app shutdown).
"""

from __future__ import annotations

import asyncio
import logging

from .dispatcher import Dispatcher
from .telegram import LONG_POLL_TIMEOUT, TelegramClient

logger = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0


class Poller:
    def __init__(
        self,
        telegram: TelegramClient,
        dispatcher: Dispatcher,
        *,
        poll_timeout: int = LONG_POLL_TIMEOUT,
    ) -> None:
        self._telegram = telegram
        self._dispatcher = dispatcher
        self._poll_timeout = poll_timeout

    async def run(self) -> None:
        offset: int | None = None
        backoff = BACKOFF_BASE_SECONDS
        while True:
            try:
                updates = await self._telegram.get_updates(offset, timeout=self._poll_timeout)
                backoff = BACKOFF_BASE_SECONDS
                for update in updates:
                    offset = int(update["update_id"]) + 1
                    await self._dispatch(update)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — keep polling across transient failures
                logger.warning("getUpdates failed; retrying in %.0fs", backoff, exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)

    async def _dispatch(self, update: dict) -> None:
        try:
            await self._dispatcher.handle_update(update)
        except Exception:  # noqa: BLE001 — one bad update must not kill the poll loop
            logger.exception("error handling update %s", update.get("update_id"))
