"""FastAPI application for the bot.

The bot's only inbound HTTP surface is the **health probes** — nothing dials it: the controller is
reached outbound over surface ① and its fleet stream is subscribed to from this lifespan
(:mod:`kubecoder_bot.stream`), while Telegram is reached outbound via PTB long-polling, also driven
from here. The probes are unauthenticated. On startup, when a bot token is configured, the lifespan
initialises the PTB Application, clears any stale native "/" command menu (``deleteMyCommands``) and
sets the bot's profile description + short description (identity chrome), subscribes to the fleet
stream, and starts polling; on shutdown it stops the updater, the application, the subscription and
the clients in order. The subscription is what pulls the fleet, once per connect, to seed the state
the bot holds (``EventRenderer.seed``): the bot decides for itself what a pushed change means, and
it can only do that against a baseline. D024 is untouched by that — the seed is a fetch, not a
store, and the bot still reconciles on demand (``Envs`` / ``/ls``) and from each frame. The
native slash-command menu is deliberately not registered — the persistent reply-keyboard action bar
is the entry surface, and ``deleteMyCommands`` keeps any menu left by an earlier build cleared. A
token-less boot skips all of that so tests and a no-token deploy start fully offline.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response

from .context import BotContext

logger = logging.getLogger(__name__)

# The bot's profile identity chrome, set at startup (BT-05). The description is the "What can
# this bot do?" empty-chat blurb; the short description is the profile "About" line. Both are
# cosmetic — a failure setting them is non-fatal.
_BOT_DESCRIPTION = (
    "KubeCoder runs a dedicated development environment in Kubernetes for each of your "
    "projects. Use this bot to create new environments, open and manage the ones you have, "
    "and check cluster capacity — straight from the action bar. Tap Create to start one, "
    "Envs to see yours, or Capacity to check headroom."
)
_BOT_SHORT_DESCRIPTION = (
    "Control surface for KubeCoder — your per-project dev environments running in Kubernetes."
)


def _polling(context: BotContext) -> bool:
    app = context.application
    return app is not None and app.updater is not None and app.updater.running


def create_app(context: BotContext) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        application = context.application
        if application is not None:
            await application.initialize()
            try:
                # Clear any stale native "/" command menu robustly by code (R8): the entry
                # surface is the persistent reply-keyboard action bar, so there is no command
                # menu to keep — deleteMyCommands is idempotent, safe on every boot. Set the
                # profile description chrome in the same non-fatal block.
                await application.bot.delete_my_commands()
                await application.bot.set_my_description(_BOT_DESCRIPTION)
                await application.bot.set_my_short_description(_BOT_SHORT_DESCRIPTION)
            except Exception:  # noqa: BLE001 — cosmetic startup chrome; don't block startup on it
                logger.warning("setting bot startup chrome failed", exc_info=True)
            if context.stream is not None:
                # Subscribe BEFORE the fleet is fetched: the subscriber runs the seed itself, with
                # the stream already open, so a change landing between the two rides the stream and
                # is applied against the baseline rather than lost. It renders nothing until the
                # seed returns — a bot that seeded nothing would announce the whole fleet — and a
                # controller that will not answer is a reconnect, not a failed boot.
                context.stream.start()
            if context.enable_polling:
                await application.start()
                await application.updater.start_polling()
                logger.info("bot started; long-polling Telegram for updates")
        else:
            logger.warning("KUBECODER_BOT_TOKEN unset; Telegram polling disabled")
        try:
            yield
        finally:
            if context.stream is not None:
                await context.stream.stop()
            if application is not None:
                if application.updater is not None and application.updater.running:
                    await application.updater.stop()
                if application.running:
                    await application.stop()
                await application.shutdown()
            await context.aclose()

    app = FastAPI(title="KubeCoder bot", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, object]:
        # Ready unless the bot is meant to be polling but its updater has died.
        polling_ok = (not context.enable_polling) or _polling(context)
        if not polling_ok:
            response.status_code = 503
        return {"status": "ok" if polling_ok else "not-ready", "polling": _polling(context)}

    return app
