"""Bot configuration — read entirely from the pod environment.

The bot holds **no** business config: it is a pure adapter (D017/D040). Everything it
needs is operational and secret-backed:

- ``KUBECODER_BOT_TOKEN`` — the Telegram bot token (ESO leaf ``kubecoder-bot-token``).
- ``KUBECODER_CONTROLLER_URL`` — base URL of the controller REST API (surface ①), e.g.
  ``http://kubecoder-controller:8080``.
- ``KUBECODER_API_TOKEN`` — the surface ① bearer the bot calls the controller with
  (ESO leaf ``kubecoder-api-token``; the same token the controller validates).
- ``KUBECODER_CALLBACK_SECRET`` — the shared secret the bot validates on inbound
  ``POST /callbacks`` (ESO leaf ``kubecoder-callback-secret``; surface ②).
- ``KUBECODER_ALLOWED_CHAT_IDS`` — CSV of authorised Telegram chat ids (R5/Q013;
  multiple ids supported). Empty ⇒ the bot answers nobody (safe default).
- ``KUBECODER_TELEGRAM_API_BASE`` — Telegram Bot API base (override for tests).
- ``KUBECODER_HEADLAMP_LOGS_URL`` — opaque deep-link template for the env pod's container
  logs in Headlamp; the literal ``{env_id}`` token is substituted with the env id when the
  setup-failed block is rendered. Unset ⇒ the failed block carries no Headlamp link. The
  value is operator-owned (it holds the real host/cluster/namespace/container path); the bot
  never parses it.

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
    api_token: str | None  # surface ① bearer
    callback_secret: str | None  # surface ② shared secret (validates /callbacks)
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    headlamp_logs_url: str | None = None  # opaque deep-link template ({env_id} token)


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
        api_token=environ.get("KUBECODER_API_TOKEN"),
        callback_secret=environ.get("KUBECODER_CALLBACK_SECRET"),
        allowed_chat_ids=_parse_chat_ids(environ.get("KUBECODER_ALLOWED_CHAT_IDS")),
        telegram_api_base=environ.get("KUBECODER_TELEGRAM_API_BASE", DEFAULT_TELEGRAM_API_BASE),
        headlamp_logs_url=environ.get("KUBECODER_HEADLAMP_LOGS_URL"),
    )
