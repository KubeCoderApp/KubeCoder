from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from kubecoder_worker.app import create_app
from kubecoder_worker.context import WorkerContext
from kubecoder_worker.steps import SetupState, run_setup

AUTH = {"Authorization": "Bearer env-token"}


def _client(ctx: WorkerContext) -> TestClient:
    state = SetupState([])
    run_setup([], state)  # no steps → immediately ready
    ctx.setup_state = state
    return TestClient(create_app(ctx))


def test_status_requires_token(make_context: Callable[..., WorkerContext]) -> None:
    client = _client(make_context())

    no_token = client.get("/status")
    assert no_token.status_code == 401
    assert no_token.headers["content-type"].startswith("application/problem+json")
    assert no_token.json()["type"] == "unauthenticated"

    wrong = client.get("/status", headers={"Authorization": "Bearer not-it"})
    assert wrong.status_code == 401

    ok = client.get("/status", headers=AUTH)
    assert ok.status_code == 200
    assert ok.json()["envId"] == "ns-proj-abc123"


def test_healthz_and_readyz_need_no_token(make_context: Callable[..., WorkerContext]) -> None:
    client = _client(make_context())
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200  # SetupState([]) → ready


def test_code_tunnel_status_enabled(make_context: Callable[..., WorkerContext]) -> None:
    client = _client(make_context(tunnel=True))
    resp = client.get("/capabilities/code-tunnel", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["state"] == "inactive"


def test_code_tunnel_capability_unavailable(make_context: Callable[..., WorkerContext]) -> None:
    client = _client(make_context(tunnel=False))
    resp = client.get("/capabilities/code-tunnel", headers=AUTH)
    assert resp.status_code == 409
    body = resp.json()
    assert body["type"] == "capability-unavailable"
    assert resp.headers["content-type"].startswith("application/problem+json")


def test_claude_code_status(make_context: Callable[..., WorkerContext]) -> None:
    client = _client(make_context())
    resp = client.get("/capabilities/claude-code", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is True
    assert body["sessionState"] == "stopped"  # no tmux session in tests
