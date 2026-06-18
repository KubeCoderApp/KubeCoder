from __future__ import annotations

from fastapi.testclient import TestClient

from kubecoder_bot.app import create_app

from .conftest import make_context, make_settings


def test_healthz(telegram, controller) -> None:
    context = make_context(make_settings(), telegram, controller)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
