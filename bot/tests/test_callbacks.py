"""The surface-② callback sink (``POST /callbacks``) — AC7.

Driven through ``TestClient`` so the real auth/dedup/ack path runs; the background render
task executes (with the fake Telegram client) before the test client returns.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from kubecoder_bot.app import create_app
from kubecoder_contracts import EventType

from .conftest import (
    CHAT_ID,
    event,
    make_context,
    make_settings,
    ready_env,
)


def _client(telegram, controller) -> TestClient:
    settings = make_settings(callback_secret="cb-secret")  # bot_token=None ⇒ offline
    context = make_context(settings, telegram, controller)
    return TestClient(create_app(context))


def _event_json() -> dict:
    return event(EventType.ready, ready_env()).model_dump(by_alias=True, mode="json")


def test_health_and_ready(telegram, controller) -> None:
    with _client(telegram, controller) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        ready = client.get("/readyz")
        assert ready.status_code == 200  # no bot token → polling not required


def test_missing_secret_is_401(telegram, controller) -> None:
    with _client(telegram, controller) as client:
        resp = client.post("/callbacks", json=_event_json())
    assert resp.status_code == 401
    assert telegram.sent == []  # nothing rendered


def test_wrong_secret_is_401(telegram, controller) -> None:
    with _client(telegram, controller) as client:
        resp = client.post(
            "/callbacks", json=_event_json(), headers={"Authorization": "Bearer nope"}
        )
    assert resp.status_code == 401


def test_valid_secret_accepts_and_renders(telegram, controller) -> None:
    with _client(telegram, controller) as client:
        resp = client.post(
            "/callbacks", json=_event_json(), headers={"Authorization": "Bearer cb-secret"}
        )
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}
    # untracked env → broadcast to the one allow-listed chat
    assert [chat for chat, _t, _b in telegram.sent] == [CHAT_ID]
    assert "Ready" in telegram.sent[0][1]


def test_duplicate_event_id_renders_once(telegram, controller) -> None:
    body = _event_json()
    headers = {"Authorization": "Bearer cb-secret"}
    with _client(telegram, controller) as client:
        first = client.post("/callbacks", json=body, headers=headers)
        second = client.post("/callbacks", json=body, headers=headers)
    assert first.json() == {"status": "accepted"}
    assert second.json() == {"status": "duplicate"}
    assert len(telegram.sent) == 1  # rendered exactly once


def test_malformed_body_is_400(telegram, controller) -> None:
    with _client(telegram, controller) as client:
        resp = client.post(
            "/callbacks", json={"not": "an event"}, headers={"Authorization": "Bearer cb-secret"}
        )
    assert resp.status_code == 400
