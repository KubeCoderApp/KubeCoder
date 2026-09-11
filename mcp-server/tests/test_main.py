"""The entrypoint's serving call and its shutdown.

``main`` runs whole with ``uvicorn.Server.run`` replaced by a recorder; the shutdown test serves the
adapter on a socket.
"""

from __future__ import annotations

import asyncio
import json
import signal
import socket
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn
from sse_starlette.sse import AppStatus

from kubecoder_mcp import main as mcp_main
from kubecoder_mcp.server import build_app

from .conftest import env_json, make_context, make_settings


def test_the_graceful_shutdown_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unbounded, uvicorn's drain waits on a client's held-open `GET /mcp` stream, which nothing
    # closes from this end. The bound must also stay inside the pod's termination grace (the chart
    # sets none, so Kubernetes' 30s default), or the kill outruns it and it buys nothing.
    served: list[uvicorn.Server] = []

    def record(server: uvicorn.Server, sockets: Any = None) -> None:
        served.append(server)
        server.started = True

    monkeypatch.setattr(uvicorn.Server, "run", record)
    monkeypatch.setattr(mcp_main, "load_settings", make_settings)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", True)

    mcp_main.main()

    [server] = served
    assert server.config.timeout_graceful_shutdown == mcp_main.GRACEFUL_SHUTDOWN_TIMEOUT
    assert 0 < mcp_main.CALL_DRAIN_SECONDS < mcp_main.GRACEFUL_SHUTDOWN_TIMEOUT < 30


def _get_environment(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_environment", "arguments": arguments},
    }


def test_a_call_in_flight_at_sigterm_answers_on_its_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real uvicorn server on a socket, stopped through its SIGTERM handler. It runs on its own
    thread, where uvicorn installs no signal handlers, so calling the handler does not re-raise
    SIGTERM at this process when the server exits. One held call returns inside the drain and
    completes; one never returns and answers a tool error. An MCP client whose stream ends without
    an answer waits out its own per-call timeout."""
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", True)
    monkeypatch.setattr(mcp_main, "CALL_DRAIN_SECONDS", 2)
    held: list[str] = []

    async def answers_during_the_drain(_: httpx.Request) -> httpx.Response:
        held.append("e-1")
        while not server.should_exit:
            await asyncio.sleep(0.05)
        await asyncio.sleep(1)  # past sse_starlette's half-second shutdown poll
        return httpx.Response(200, json=env_json("e-1"))

    async def never_answers(_: httpx.Request) -> httpx.Response:
        held.append("e-7")
        await asyncio.Event().wait()
        raise AssertionError("only the drain ends this call")

    context = make_context(answers_during_the_drain, env_wait_handler=never_answers)
    server = mcp_main.build_uvicorn_server(build_app(context), context)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        assert time.monotonic() < deadline, "the server did not start"
        time.sleep(0.01)

    async def call(arguments: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            async with client.stream(
                "POST",
                "/mcp",
                json=_get_environment(arguments),
                headers={"accept": "application/json, text/event-stream"},
            ) as response:
                assert response.headers["content-type"].startswith("text/event-stream")
                data = [line async for line in response.aiter_lines() if line.startswith("data: ")]
        [reply] = data
        return json.loads(reply.removeprefix("data: "))

    async def sigterm_once_both_are_held() -> None:
        while len(held) < 2:
            await asyncio.sleep(0.01)
        server.handle_exit(signal.SIGTERM, None)

    async def _run() -> tuple[dict[str, Any], dict[str, Any]]:
        completed, cut, _ = await asyncio.gather(
            call({"env": "e-1"}),
            call({"env": "e-7", "wait": "ready"}),
            sigterm_once_both_are_held(),
        )
        return completed, cut

    completed, cut = asyncio.run(_run())
    thread.join(timeout=mcp_main.GRACEFUL_SHUTDOWN_TIMEOUT)

    assert not thread.is_alive()
    assert completed["result"]["isError"] is False
    assert completed["result"]["structuredContent"]["envId"] == "e-1"
    assert cut["result"]["isError"] is True
    assert "shut down" in cut["result"]["content"][0]["text"]
