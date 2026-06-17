from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from kubecoder_worker.app import create_app
from kubecoder_worker.context import WorkerContext
from kubecoder_worker.steps import SetupState, Step, run_setup


def test_healthz(make_context: Callable[..., WorkerContext]) -> None:
    client = TestClient(create_app(make_context()))
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_readyz_503_until_setup_completes(make_context: Callable[..., WorkerContext]) -> None:
    ctx = make_context()
    ctx.setup_state = SetupState(["github-auth", "launch-claude"])
    client = TestClient(create_app(ctx))

    resp = client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["ready"] is False
    assert [s["status"] for s in body["steps"]] == ["pending", "pending"]


def test_readyz_200_when_all_steps_done(make_context: Callable[..., WorkerContext]) -> None:
    ctx = make_context()
    ctx.setup_state = SetupState(["github-auth", "launch-claude"])
    run_setup(
        [Step("github-auth", lambda: None), Step("launch-claude", lambda: None)],
        ctx.setup_state,
    )
    client = TestClient(create_app(ctx))

    resp = client.get("/readyz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ready"] is True
    assert body["phase"] == "ready"
    assert [s["status"] for s in body["steps"]] == ["done", "done"]
