"""The wired-together bot runtime: settings + the two HTTP clients (Telegram, controller),
the ephemeral state, the dispatcher, and the long-poll task.

Built once at startup (main.py) and shared by the app; tests construct it directly with
fakes (a ``MockTransport`` httpx client, or a hand-rolled fake Telegram/controller).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

import httpx

from .config import Settings
from .controller_client import CONTROLLER_TIMEOUT_SECONDS, ControllerClient
from .dispatcher import Dispatcher
from .poller import Poller
from .state import BotState
from .telegram import _HTTP_TIMEOUT, TelegramClient

logger = logging.getLogger(__name__)


@dataclass
class BotContext:
    settings: Settings
    telegram: TelegramClient
    controller: ControllerClient
    state: BotState
    dispatcher: Dispatcher
    poller: Poller
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)
    _poller_task: asyncio.Task | None = None

    def start_poller(self) -> None:
        if self._poller_task is None:
            self._poller_task = asyncio.create_task(self.poller.run(), name="telegram-poller")

    async def stop_poller(self) -> None:
        if self._poller_task is None:
            return
        self._poller_task.cancel()
        try:
            await self._poller_task
        except asyncio.CancelledError:
            pass
        self._poller_task = None

    def poller_alive(self) -> bool:
        return self._poller_task is not None and not self._poller_task.done()

    async def aclose(self) -> None:
        for client in self.http_clients:
            await client.aclose()


def build_context(settings: Settings) -> BotContext:
    telegram_http = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    controller_http = httpx.AsyncClient(timeout=CONTROLLER_TIMEOUT_SECONDS)
    telegram = TelegramClient(
        telegram_http, settings.bot_token, api_base=settings.telegram_api_base
    )
    controller = ControllerClient(controller_http, settings.controller_url, settings.api_token)
    state = BotState()
    dispatcher = Dispatcher(settings, telegram, controller, state)
    poller = Poller(telegram, dispatcher)
    return BotContext(
        settings=settings,
        telegram=telegram,
        controller=controller,
        state=state,
        dispatcher=dispatcher,
        poller=poller,
        http_clients=[telegram_http, controller_http],
    )
