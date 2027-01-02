"""Shared fixtures + harnesses for the MCP adapter tests.

Two boundaries, two harnesses — both faithful (no new fakes of controlled components):

- **The controller (surface ①)** is faked at the HTTP boundary with an ``httpx.MockTransport``
  (mirroring ``bot/tests/test_controller_client.py``): the adapter's real
  :class:`~kubecoder_mcp.controller_client.ControllerClient` runs, only the network is stubbed. A
  recording ``handler`` closure captures the method/URL/bearer/body each tool call produced.
- **The MCP surface** is exercised through the **real MCP protocol**: :func:`mcp_session` connects a
  real ``ClientSession`` to the adapter's server over in-memory streams; :func:`http_mcp_session`
  drives the **real Streamable-HTTP transport** in-process via an ``httpx`` ASGI transport. Both run
  the full server (tool dispatch, structured content, ``isError`` conversion) — nothing about the
  tool layer is stubbed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from kubecoder_mcp.config import Settings
from kubecoder_mcp.context import AdapterContext
from kubecoder_mcp.controller_client import ControllerClient
from kubecoder_mcp.server import build_app, build_server

CONTROLLER_URL = "http://controller:8080"
CLIENT_TOKEN = "api-token"

Handler = Callable[[httpx.Request], httpx.Response]


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "controller_url": CONTROLLER_URL,
        "client_token": CLIENT_TOKEN,
        "mcp_host": "0.0.0.0",
        "mcp_port": 8080,
        "mcp_auth_token": None,
        "oidc": None,
        "allowed_subjects": frozenset(),
    }
    base.update(overrides)
    return Settings(**base)


def make_client(handler: Handler) -> ControllerClient:
    """A real ``ControllerClient`` whose transport is an ``httpx.MockTransport`` on ``handler``."""
    return ControllerClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)), CONTROLLER_URL, CLIENT_TOKEN
    )


def make_context(
    handler: Handler,
    *,
    settings: Settings | None = None,
    project_handler: Handler | None = None,
    stream_handler: Handler | None = None,
    env_wait_handler: Handler | None = None,
) -> AdapterContext:
    """A context whose four controller clients ride ``httpx.MockTransport``. ``handler`` backs the
    default client (env tools without a wait, the fast ``list_projects`` GET, the session lifecycle
    + drive ops); ``project_handler`` (defaults to ``handler``) backs the dedicated long-read
    ``project_controller`` the run-verbs ride; ``stream_handler`` (defaults to ``handler``) backs
    the dedicated streaming ``sessions_stream_controller`` the ``get_session_response`` long-poll
    rides; ``env_wait_handler`` (defaults to ``handler``) backs the dedicated long-read
    ``env_wait_controller`` an env call carrying ``wait=ready|settled`` rides — pass a distinct one
    to prove which client a tool used."""
    settings = settings or make_settings()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    controller = ControllerClient(http, settings.controller_url, settings.client_token)
    project_http = httpx.AsyncClient(transport=httpx.MockTransport(project_handler or handler))
    project_controller = ControllerClient(
        project_http, settings.controller_url, settings.client_token
    )
    stream_http = httpx.AsyncClient(transport=httpx.MockTransport(stream_handler or handler))
    sessions_stream_controller = ControllerClient(
        stream_http, settings.controller_url, settings.client_token
    )
    env_wait_http = httpx.AsyncClient(transport=httpx.MockTransport(env_wait_handler or handler))
    env_wait_controller = ControllerClient(
        env_wait_http, settings.controller_url, settings.client_token
    )
    return AdapterContext(
        settings=settings,
        controller=controller,
        project_controller=project_controller,
        sessions_stream_controller=sessions_stream_controller,
        env_wait_controller=env_wait_controller,
        http_clients=[http, project_http, stream_http, env_wait_http],
    )


def env_json(
    env_id: str = "e-1", status: str = "running", mode: str = "normal", **extra: Any
) -> dict[str, Any]:
    """A minimal valid ``Environment`` wire body (camelCase), mirroring the bot's test fixture."""
    return {
        "envId": env_id,
        "repo": "pvginkel/DesignAssistant",
        "repos": [
            {
                "url": "https://github.com/pvginkel/DesignAssistant.git",
                "dir": "/work/DesignAssistant",
                "shared": False,
                "ref": None,
            }
        ],
        "profile": "claude-dev",
        "status": status,
        "mode": mode,
        "capabilities": {
            "capacityExempt": {"enabled": False},
            "codeTunnel": {"enabled": True, "state": "inactive"},
            "editor": {
                "state": "none",
                "address": None,
                "basePath": f"/code/{env_id}",
                "opens": None,
            },
            "fleetAdmin": {"enabled": False},
            "github": {"level": "rw"},
            "samba": {"enabled": True},
            "sshd": {"enabled": False, "state": "disabled"},
        },
        "endpoints": {"host": f"{env_id}.home", "dnsName": f"{env_id}.home"},
        "setupRunning": False,
        "memoryLimit": "8Gi",
        "storage": {"envFolder": f"/zfs/{env_id}"},
        "createdAt": "2026-06-16T18:24:55Z",
        "updatedAt": "2026-06-16T18:25:40Z",
        "lastEnvActivity": None,
        "managedBy": None,
        **extra,
    }


# --- MCP protocol harnesses -------------------------------------------------------------


@asynccontextmanager
async def mcp_session(context: AdapterContext) -> AsyncIterator[ClientSession]:
    """A real MCP ``ClientSession`` connected to the adapter's server over in-memory streams."""
    server = build_server(context)
    async with create_connected_server_and_client_session(server) as session:
        yield session


@asynccontextmanager
async def http_mcp_session(
    context: AdapterContext, *, headers: dict[str, str] | None = None
) -> AsyncIterator[ClientSession]:
    """A real MCP ``ClientSession`` connected over the **Streamable-HTTP transport** — the app is
    served in-process through an ``httpx`` ASGI transport (no port binding). ``headers`` rides every
    request the transport makes, which is how a test presents a north-leg credential."""
    app = build_app(context)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp.test", headers=headers or {}
    )
    async with app.router.lifespan_context(app):
        async with streamable_http_client("http://mcp.test/mcp", http_client=http_client) as (
            read,
            write,
            _,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    await http_client.aclose()


def run(coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    return asyncio.run(coro_factory())


def call_tool(context: AdapterContext, name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Drive one tool through the real MCP protocol and return its ``CallToolResult``."""

    async def _run() -> CallToolResult:
        async with mcp_session(context) as session:
            return await session.call_tool(name, arguments)

    return asyncio.run(_run())


def list_tool_names(context: AdapterContext) -> list[str]:
    async def _run() -> list[str]:
        async with mcp_session(context) as session:
            tools = await session.list_tools()
            return sorted(t.name for t in tools.tools)

    return asyncio.run(_run())


def tool_error_text(result: CallToolResult) -> str:
    """The text of an ``isError`` tool result (the LLM-facing rejection message)."""
    assert result.isError, "expected an isError tool result"
    return "".join(block.text for block in result.content if getattr(block, "type", None) == "text")
