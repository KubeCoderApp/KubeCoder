"""Entrypoint: load settings, wire the runtime, and serve the bot's health probes on :8080 while
it subscribes to the controller's fleet stream and long-polls Telegram for updates."""

from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .config import SettingsError, load_settings
from .context import build_context

logger = logging.getLogger(__name__)

# The ceiling on uvicorn's graceful shutdown — the controller's bound (its main.py). The drain
# otherwise waits for every open connection to close before a signalled pod exits. It must stay
# inside the pod's termination grace period — the chart sets none, so Kubernetes' 30s default.
GRACEFUL_SHUTDOWN_TIMEOUT = 10


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO; PTB's Telegram URLs embed the bot token
    # (…/bot<TOKEN>/getUpdates), so keep httpx at WARNING to avoid leaking it into pod logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = load_settings()
    except SettingsError as exc:
        raise SystemExit(f"refusing to start: {exc}") from exc
    context = build_context(settings)
    app = create_app(context)
    logger.info(
        "bot config loaded: controller=%s, %d UI chat(s), %d alerts chat(s), bot-token=%s",
        settings.controller_url,
        len(settings.allowed_chat_ids),
        len(settings.alert_chat_ids),
        "set" if settings.bot_token else "MISSING",
    )
    uvicorn.run(app, host="0.0.0.0", port=8080, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT)


if __name__ == "__main__":
    main()
