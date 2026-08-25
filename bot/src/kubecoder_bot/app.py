"""FastAPI application for the bot.

The bot's only inbound HTTP surface is the surface-② callback sink (``POST /callbacks``);
Telegram is reached *outbound* via PTB long-polling, driven from this lifespan. Health
probes are unauthenticated. On startup, when a bot token is configured, the lifespan
initialises the PTB Application, clears any stale native "/" command menu (``deleteMyCommands``)
and sets the bot's profile description + short description (identity chrome), and starts polling;
on shutdown it stops the updater, the application, and the clients in order. Startup pulls the fleet
once, to seed the state the bot holds (``EventRenderer.seed``): the bot decides for itself what a
pushed change means, and it can only do that against a baseline. D024 is untouched by that — the
seed is a fetch, not a store, and the bot still reconciles on demand (``Envs`` / ``/ls``) and from
each delivery's own snapshot. The native slash-command menu is deliberately not
registered — the persistent reply-keyboard action bar is the entry surface, and
``deleteMyCommands`` keeps any menu left by an earlier build cleared. A token-less boot skips all
of that so tests and a no-token deploy start fully offline.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response
from pydantic import ValidationError

from kubecoder_contracts import EventEnvelope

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


def _valid_secret(authorization: str | None, expected: str | None) -> bool:
    if not expected or not authorization:
        return False
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return secrets.compare_digest(token, expected)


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
            if context.events is not None:
                # Before the sink can serve: an env present at the seed is adopted silently, so
                # only a change observed against it is announced. Unlike the chrome above this is
                # NOT best-effort — a boot that seeded nothing would announce the whole fleet.
                await context.events.seed()
            if context.enable_polling:
                await application.start()
                await application.updater.start_polling()
                logger.info("bot started; long-polling Telegram for updates")
        else:
            logger.warning("KUBECODER_BOT_TOKEN unset; Telegram polling disabled")
        try:
            yield
        finally:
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

    @app.post("/callbacks")
    async def callbacks(
        request: Request,
        background: BackgroundTasks,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        # Surface ②: validate the shared secret first (R5/R4) — 401 on bad/absent secret.
        if not _valid_secret(authorization, context.settings.callback_secret):
            raise HTTPException(status_code=401, detail="invalid callback secret")
        try:
            envelope = EventEnvelope.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="malformed event") from exc
        # De-duplicate by id (at-least-once delivery, D025) — render each id at most once.
        if not context.state.mark_seen(envelope.id):
            return {"status": "duplicate"}
        # Ack fast; render to Telegram after the response so a slow Telegram call never
        # makes the controller think delivery failed and retry (surface ② sink contract).
        if context.events is not None:
            background.add_task(context.events.handle_event, envelope)
        return {"status": "accepted"}

    return app
