from __future__ import annotations

from fastapi.testclient import TestClient

from kubecoder_bot.app import create_app
from kubecoder_bot.context import BotContext
from kubecoder_bot.state import BotState

from .conftest import make_settings, make_sink_context


def test_healthz(controller) -> None:
    context, _ = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


def test_readyz_offline_boot_is_ready(controller) -> None:
    # Token-less boot: no Application, polling not required → /readyz stays ready.
    context = BotContext(
        settings=make_settings(bot_token=None),
        controller=controller,  # type: ignore[arg-type]
        state=BotState(),
        application=None,
        events=None,
        enable_polling=False,
        http_clients=[],
    )
    with TestClient(create_app(context)) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 200
        assert resp.json()["polling"] is False
