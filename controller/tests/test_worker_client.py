from __future__ import annotations

import asyncio

import httpx
import pytest

from kubecoder_controller.worker_client import WorkerClient, WorkerUnreachable


def _client(handler) -> WorkerClient:
    return WorkerClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_start_tunnel_targets_pod_ip_with_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"state": "active", "url": "https://vscode.dev/tunnel/x"})

    status = asyncio.run(_client(handler).start_tunnel("10.2.0.9", "env-token"))

    assert seen["url"] == "http://10.2.0.9:44555/capabilities/code-tunnel/start"
    assert seen["method"] == "POST"
    assert seen["auth"] == "Bearer env-token"
    assert status.state == "active"
    assert status.url == "https://vscode.dev/tunnel/x"


def test_get_tunnel_parses_login_required() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "state": "login_required",
                "verificationUri": "https://github.com/login/device",
                "userCode": "ABCD-1234",
            },
        )

    status = asyncio.run(_client(handler).get_tunnel("10.2.0.9", "t"))
    assert status.state == "login_required"
    assert status.user_code == "ABCD-1234"


def test_stop_tunnel_accepts_204() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/capabilities/code-tunnel/stop"
        return httpx.Response(204)

    asyncio.run(_client(handler).stop_tunnel("10.2.0.9", "t"))  # no raise


def test_connect_error_maps_to_unreachable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(WorkerUnreachable):
        asyncio.run(_client(handler).get_status("10.2.0.9", "t"))
