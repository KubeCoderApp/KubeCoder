"""The surface-② callback sink (``POST /callbacks``) — AC7, end to end.

Driven through ``TestClient`` so the real auth/dedup/ack path runs and the lifespan
initialises the PTB Application; the background render task executes (capturing the outbound
Telegram payload on the application's :class:`RecordingRequest`) before the test client
returns.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from kubecoder_bot.app import create_app
from kubecoder_contracts import EventType

from .conftest import (
    CHAT_ID,
    event,
    make_sink_context,
    ready_env,
)

_HEADERS = {"Authorization": "Bearer cb-secret"}


def _event_json() -> dict:
    return event(EventType.ready, ready_env()).model_dump(by_alias=True, mode="json")


def test_missing_secret_is_401(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json())
    assert resp.status_code == 401
    assert rec.of("sendMessage") == []  # nothing rendered


def test_wrong_secret_is_401(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json(), headers={"Authorization": "Bearer x"})
    assert resp.status_code == 401


def test_valid_secret_accepts_and_renders(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json(), headers=_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}
    # untracked env → broadcast to the one allow-listed chat
    sends = rec.of("sendMessage")
    assert [p["chat_id"] for p in sends] == [CHAT_ID]
    assert "Ready" in sends[0]["text"]


def test_duplicate_event_id_renders_once(controller) -> None:
    context, rec = make_sink_context(controller)
    body = _event_json()
    with TestClient(create_app(context)) as client:
        first = client.post("/callbacks", json=body, headers=_HEADERS)
        second = client.post("/callbacks", json=body, headers=_HEADERS)
    assert first.json() == {"status": "accepted"}
    assert second.json() == {"status": "duplicate"}
    assert len(rec.of("sendMessage")) == 1  # rendered exactly once


def test_malformed_body_is_400(controller) -> None:
    context, _ = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json={"not": "an event"}, headers=_HEADERS)
    assert resp.status_code == 400
