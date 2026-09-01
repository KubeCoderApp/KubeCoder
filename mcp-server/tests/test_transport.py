"""The Streamable-HTTP transport surface + the north-leg bearer gate.

Proves the env tools are reachable over the **real Streamable-HTTP transport** (in-process, no port
binding) and that the optional inbound-bearer gate (the flagged north-auth knob) admits/denies as
configured."""

from __future__ import annotations

import asyncio

import httpx

from kubecoder_mcp.auth import BearerAuthMiddleware
from kubecoder_mcp.server import build_app

from .conftest import env_json, http_mcp_session, make_context, make_settings


def test_env_tools_reachable_over_streamable_http() -> None:  # CT-05 over the real transport
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=env_json("e-7"))

    context = make_context(handler)

    async def _run() -> None:
        async with http_mcp_session(context) as session:
            tools = await session.list_tools()
            assert "get_environment" in {t.name for t in tools.tools}
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False
            assert result.structuredContent["envId"] == "e-7"

    asyncio.run(_run())
    assert seen["path"] == "/environments/e-7"
    assert seen["auth"] == "Bearer api-token"


# --- the north-leg bearer gate (BearerAuthMiddleware) -----------------------------------


def _echo_app():
    async def app(scope, receive, send):  # a trivial downstream ASGI app
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def _request(app, headers: list[tuple[bytes, bytes]]) -> int:
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
    sent: dict = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]

    asyncio.run(app(scope, receive, send))
    return sent["status"]


def test_bearer_gate_rejects_missing_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret")
    assert _request(app, headers=[]) == 401


def test_bearer_gate_rejects_wrong_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret")
    assert _request(app, headers=[(b"authorization", b"Bearer nope")]) == 401


def test_bearer_gate_admits_correct_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret")
    assert _request(app, headers=[(b"authorization", b"Bearer s3cret")]) == 200


def test_bearer_gate_rejects_non_ascii_header() -> None:
    """An internet-facing listener is sent arbitrary header bytes; a comparison on ``str`` would
    raise ``TypeError`` here (a 500) instead of refusing."""
    app = BearerAuthMiddleware(_echo_app(), token="s3cret")
    assert _request(app, headers=[(b"authorization", "Bearer s3crét".encode())]) == 401


def test_bearer_gate_rejects_invalid_utf8_header() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret")
    assert _request(app, headers=[(b"authorization", b"Bearer \xff\xfe")]) == 401


def test_build_app_installs_gate_when_token_set() -> None:
    context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        settings=make_settings(mcp_auth_token="s3cret"),
    )
    app = build_app(context)
    assert any(m.cls is BearerAuthMiddleware for m in app.user_middleware)


def test_build_app_no_gate_when_token_unset() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    app = build_app(context)
    assert not any(m.cls is BearerAuthMiddleware for m in app.user_middleware)
