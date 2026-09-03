"""Bot configuration — read entirely from the pod environment.

The bot holds **no** business config: it is a pure adapter (D017/D040). Everything it
needs is operational and secret-backed:

- ``KUBECODER_BOT_TOKEN`` — the Telegram bot token (ESO leaf ``kubecoder-bot-token``).
- ``KUBECODER_CONTROLLER_URL`` — base URL of the controller REST API (surface ①), e.g.
  ``http://kubecoder-controller:8080``.
- ``KUBECODER_CLIENT_TOKEN`` — the surface ① bearer the bot calls the controller with
  (ESO leaf ``kubecoder-client-token-bot``): the bot's **own** credential, which the controller
  resolves to the named ``bot`` client. It is opaque — the bot presents it and never reads it.
- ``KUBECODER_ALLOWED_CHAT_IDS`` — CSV of authorised Telegram chat ids (R5/Q013;
  multiple ids supported). Empty ⇒ the bot answers nobody (safe default).
- ``KUBECODER_TELEGRAM_API_BASE`` — Telegram Bot API base (override for tests).
- ``KUBECODER_MANUAL_URL`` — the operator manual's public address, which the chart renders
  from the controller's ``externalBaseUrl``. Unset ⇒ the intro carries no manual pointer.

Tokens never live in code or config files — only as ESO-materialised env vars (R5).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"


@dataclass(frozen=True)
class Settings:
    """Operational settings from the pod environment (secret-backed where sensitive)."""

    bot_token: str | None  # Telegram bot token
    controller_url: str  # surface ① base URL
    client_token: str | None  # surface ① bearer
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    # The manual's public address, delivered by the chart; None ⇒ no pointer is rendered.
    manual_url: str | None = None


def _parse_chat_ids(value: str | None) -> frozenset[int]:
    """Parse the allow-list CSV into ints, skipping blanks and non-numeric junk."""
    ids: set[int] = set()
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.add(int(item))
        except ValueError:
            continue
    return frozenset(ids)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    return Settings(
        bot_token=environ.get("KUBECODER_BOT_TOKEN"),
        controller_url=environ.get("KUBECODER_CONTROLLER_URL", "http://kubecoder-controller:8080"),
        client_token=environ.get("KUBECODER_CLIENT_TOKEN"),
        allowed_chat_ids=_parse_chat_ids(environ.get("KUBECODER_ALLOWED_CHAT_IDS")),
        telegram_api_base=environ.get("KUBECODER_TELEGRAM_API_BASE", DEFAULT_TELEGRAM_API_BASE),
        manual_url=environ.get("KUBECODER_MANUAL_URL"),
    )
