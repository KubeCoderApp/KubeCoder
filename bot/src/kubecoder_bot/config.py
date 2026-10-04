"""Bot configuration — read entirely from the pod environment.

The bot holds **no** business config: it is a pure adapter (D017/D040). Everything it
needs is operational and secret-backed:

- ``KUBECODER_BOT_TOKEN`` — the Telegram bot token (ESO leaf ``kubecoder-bot-token``).
- ``KUBECODER_CONTROLLER_URL`` — base URL of the controller REST API (surface ①), e.g.
  ``http://kubecoder-controller:8080``.
- ``KUBECODER_CLIENT_TOKEN`` — the surface ① bearer the bot calls the controller with
  (ESO leaf ``kubecoder-client-token-bot``): the bot's **own** credential, which the controller
  resolves to the named ``bot`` client. It is opaque — the bot presents it and never reads it.
- ``KUBECODER_ALLOWED_CHAT_IDS`` — CSV of the UI chats' ids (R5/Q013; multiple ids supported).
  Empty ⇒ the bot answers nobody (safe default).
- ``KUBECODER_ALERT_CHAT_IDS`` — CSV of the alerts chats' ids, where every push that needs the
  operator's attention goes. Empty refuses startup: an alert with nowhere to go is lost. One id may
  sit in both lists: a private chat there holds both roles, a group the alerts role only.
- ``KUBECODER_TELEGRAM_API_BASE`` — Telegram Bot API base (override for tests).
- ``KUBECODER_MANUAL_URL`` — the operator manual's public address, which the chart renders from the
  controller's ``externalBaseUrl``; the ``/start`` welcome links it. Unset or blank refuses startup:
  the welcome has no wording without the link.

Both chat-id lists parse strictly: an entry that is not an integer refuses startup and is named,
since a list that skipped it would read as shorter — or empty — than the one configured. Group ids
are negative.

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
    manual_url: str  # the operator manual's public address
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)  # the UI chats
    alert_chat_ids: frozenset[int] = field(default_factory=frozenset)  # the alerts chats
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE


class SettingsError(ValueError):
    """The pod environment holds a setting the bot refuses to start with."""


def _parse_chat_ids(name: str, value: str | None) -> frozenset[int]:
    """Parse the ``name`` CSV of chat ids. Blanks between commas are skipped; any other entry that
    is not an integer raises, naming the variable and the entry."""
    ids: set[int] = set()
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.add(int(item))
        except ValueError:
            raise SettingsError(f"{name}: {item!r} is not a chat id") from None
    return frozenset(ids)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read the settings, raising :class:`SettingsError` for a chat-id entry that is not an integer,
    for an empty alerts list and for an unset or blank manual address."""
    environ = os.environ if environ is None else environ
    alert_chat_ids = _parse_chat_ids(
        "KUBECODER_ALERT_CHAT_IDS", environ.get("KUBECODER_ALERT_CHAT_IDS")
    )
    if not alert_chat_ids:
        raise SettingsError("KUBECODER_ALERT_CHAT_IDS is empty: alerts would reach no chat")
    manual_url = (environ.get("KUBECODER_MANUAL_URL") or "").strip()
    if not manual_url:
        raise SettingsError("KUBECODER_MANUAL_URL is empty: the /start welcome links the manual")
    return Settings(
        bot_token=environ.get("KUBECODER_BOT_TOKEN"),
        controller_url=environ.get("KUBECODER_CONTROLLER_URL", "http://kubecoder-controller:8080"),
        client_token=environ.get("KUBECODER_CLIENT_TOKEN"),
        manual_url=manual_url,
        allowed_chat_ids=_parse_chat_ids(
            "KUBECODER_ALLOWED_CHAT_IDS", environ.get("KUBECODER_ALLOWED_CHAT_IDS")
        ),
        alert_chat_ids=alert_chat_ids,
        telegram_api_base=environ.get("KUBECODER_TELEGRAM_API_BASE", DEFAULT_TELEGRAM_API_BASE),
    )
