"""FastAPI application for the bot.

The bot's only inbound HTTP surface is the surface-② callback sink (``POST /callbacks``);
Telegram is reached *outbound* via long-polling (see :mod:`kubecoder_bot.poller`). Health
probes are unauthenticated. On startup the lifespan registers the command menu, reconciles
from the controller (D024), and starts the poll loop — but only when a bot token is
configured, so tests and a token-less boot stay fully offline.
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
from .dispatcher import BOT_COMMANDS

logger = logging.getLogger(__name__)


def _valid_secret(authorization: str | None, expected: str | None) -> bool:
    if not expected or not authorization:
        return False
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    return secrets.compare_digest(token, expected)


def create_app(context: BotContext) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if context.settings.bot_token:
            try:
                await context.telegram.set_my_commands(BOT_COMMANDS)
            except Exception:  # noqa: BLE001 — cosmetic; don't block startup on it
                logger.warning("setMyCommands failed", exc_info=True)
            await context.dispatcher.reconcile()
            context.start_poller()
            logger.info("bot started; long-polling Telegram for updates")
        else:
            logger.warning("KUBECODER_BOT_TOKEN unset; Telegram polling disabled")
        try:
            yield
        finally:
            await context.stop_poller()
            await context.aclose()

    app = FastAPI(title="KubeCoder bot", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, object]:
        # Ready unless the bot is meant to be polling but its loop has died.
        polling_ok = (not context.settings.bot_token) or context.poller_alive()
        if not polling_ok:
            response.status_code = 503
        return {"status": "ok" if polling_ok else "not-ready", "polling": context.poller_alive()}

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
        background.add_task(context.dispatcher.handle_event, envelope)
        return {"status": "accepted"}

    return app
