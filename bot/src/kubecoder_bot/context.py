"""The wired-together bot runtime: settings, the PTB :class:`~telegram.ext.Application`
(inbound Telegram), the controller client (surface ①), the bot-global state, and the
surface-② event renderer.

Built once at startup (:mod:`kubecoder_bot.main`) and shared by the FastAPI app
(:mod:`kubecoder_bot.app`). Tests construct an :class:`~telegram.ext.Application` directly
with a recording transport and build a :class:`BotContext` around it.

The Application is built only when a bot token is configured; a token-less boot leaves it
``None`` so the service still starts (health + the offline sink) without contacting
Telegram. PTB's :class:`~telegram.ext.AIORateLimiter` is enabled at build time — it is the
built-in handling for Telegram's 429s, and opting in later would touch every send path.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx
from telegram.ext import AIORateLimiter, Application, ApplicationBuilder
from telegram.request import BaseRequest

from .config import Settings
from .controller_client import CONTROLLER_TIMEOUT_SECONDS, ControllerClient
from .events import EventRenderer
from .handlers import register_handlers
from .state import BotState

logger = logging.getLogger(__name__)


@dataclass
class BotContext:
    settings: Settings
    controller: ControllerClient
    state: BotState
    application: Application | None  # None ⇒ token-less offline boot (no Telegram)
    events: EventRenderer | None  # None ⇒ no bot to render surface ② events to
    enable_polling: bool = False  # drive updater.start_polling() from the lifespan
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)

    async def aclose(self) -> None:
        for client in self.http_clients:
            await client.aclose()


def build_application(
    settings: Settings,
    controller: ControllerClient,
    state: BotState,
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
    register_handlers(application)
    return application


def build_context(settings: Settings) -> BotContext:
    controller_http = httpx.AsyncClient(timeout=CONTROLLER_TIMEOUT_SECONDS)
    controller = ControllerClient(controller_http, settings.controller_url, settings.api_token)
    state = BotState()
    if settings.bot_token:
        application = build_application(settings, controller, state)
        events = EventRenderer(application.bot, state, settings)
    else:
        application = None
        events = None
    return BotContext(
        settings=settings,
        controller=controller,
        state=state,
        application=application,
        events=events,
        enable_polling=bool(settings.bot_token),
        http_clients=[controller_http],
    )


async def reconcile(controller: ControllerClient) -> None:
    """Startup reconcile (R7/D024): pull current state so we're consistent after any
    downtime. We don't broadcast it (that would be noise) — on-demand ``/ls`` + subsequent
    events render the live picture."""
    try:
        envs = await controller.list_environments()
        logger.info("reconciled %d environment(s) from the controller", len(envs))
    except Exception:  # noqa: BLE001 — controller may not be up yet; events/`/ls` recover
        logger.warning("startup reconcile failed (controller unreachable?)", exc_info=True)
