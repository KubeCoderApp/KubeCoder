"""Entrypoint: load settings, wire the runtime, and serve the bot's health probes on :8080 while
it subscribes to the controller's fleet stream and long-polls Telegram for updates."""

from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .config import load_settings
from .context import build_context

logger = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO; PTB's Telegram URLs embed the bot token
    # (…/bot<TOKEN>/getUpdates), so keep httpx at WARNING to avoid leaking it into pod logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    context = build_context(settings)
    app = create_app(context)
    logger.info(
        "bot config loaded: controller=%s, %d allow-listed chat(s), bot-token=%s",
        settings.controller_url,
        len(settings.allowed_chat_ids),
        "set" if settings.bot_token else "MISSING",
    )
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
