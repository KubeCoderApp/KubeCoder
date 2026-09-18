"""The wired-together bot runtime: settings, the PTB :class:`~telegram.ext.Application`
(inbound Telegram), the controller client (surface ①), the bot-global state, the renderer that
turns the controller's pushed state into Telegram messages, and the subscription that feeds it.

Built once at startup (:mod:`kubecoder_bot.main`) and shared by the FastAPI app
(:mod:`kubecoder_bot.app`). Tests construct an :class:`~telegram.ext.Application` directly
with a recording transport and build a :class:`BotContext` around it.

The Application is built only when a bot token is configured; a token-less boot leaves it —
and, with it, the renderer and the subscription — ``None`` so the service still starts (health,
offline) without contacting Telegram or the controller. PTB's
:class:`~telegram.ext.AIORateLimiter` is enabled at build time — it is the built-in handling for
Telegram's 429s, and opting in later would touch every send path.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx
from telegram.ext import AIORateLimiter, Application, ApplicationBuilder
from telegram.request import BaseRequest

from .config import Settings
from .controller_client import CONTROLLER_TIMEOUT_SECONDS, ControllerClient
from .events import EventRenderer
from .handlers import register_handlers
from .sessions import SessionSets
from .state import BotState
from .stream import FleetSubscriber
from .timers import TimerSet


@dataclass
class BotContext:
    settings: Settings
    controller: ControllerClient
    state: BotState
    application: Application | None  # None ⇒ token-less offline boot (no Telegram)
    # The fleet subscription, which owns the renderer it feeds — None ⇒ nothing to render to.
    stream: FleetSubscriber | None
    enable_polling: bool = False  # drive updater.start_polling() from the lifespan
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)

    async def aclose(self) -> None:
        for client in self.http_clients:
            await client.aclose()


def build_application(
    settings: Settings,
    controller: ControllerClient,
    state: BotState,
    sessions: SessionSets,
    timers: TimerSet,
    *,
    request: BaseRequest | None = None,
) -> Application:
    """Build the PTB Application, stash the shared services on ``bot_data``, and register
    the handler topology. ``request`` is injected by tests (a recording transport); in
    production the default HTTPX transport is used with an :class:`AIORateLimiter` and the
    configured API base."""
    builder = ApplicationBuilder().token(settings.bot_token or "offline:token").job_queue(None)
    if request is not None:
        builder = builder.request(request).get_updates_request(request)
    else:
        builder = builder.rate_limiter(AIORateLimiter()).base_url(
            f"{settings.telegram_api_base.rstrip('/')}/bot"
        )
    application = builder.build()
    application.bot_data["controller"] = controller
    application.bot_data["state"] = state
    application.bot_data["settings"] = settings
    application.bot_data["session_sets"] = sessions
    application.bot_data["timers"] = timers
    register_handlers(application)
    return application


def build_context(settings: Settings) -> BotContext:
    controller_http = httpx.AsyncClient(timeout=CONTROLLER_TIMEOUT_SECONDS)
    controller = ControllerClient(controller_http, settings.controller_url, settings.client_token)
    state = BotState()
    # Two stores, two readers each: the renderer folds each pushed session set and timer into them,
    # the handler layer renders the Sessions and Timers screens from them.
    sessions = SessionSets()
    timers = TimerSet()
    if settings.bot_token:
        application = build_application(settings, controller, state, sessions, timers)
        renderer = EventRenderer(application, state, settings, controller, sessions, timers)
        stream = FleetSubscriber(renderer, open_stream=controller.open_stream)
    else:
        application = None
        stream = None
    return BotContext(
        settings=settings,
        controller=controller,
        state=state,
        application=application,
        stream=stream,
        enable_polling=bool(settings.bot_token),
        http_clients=[controller_http],
    )
