"""Build the adapter's MCP server + its Streamable-HTTP ASGI app.

The transport is the Python ``mcp`` SDK's Streamable-HTTP server (the first Python MCP dependency in
the repo; the north-facing mirror of the worker's Go Streamable-HTTP transport). Tool families
register onto one :class:`~mcp.server.fastmcp.FastMCP` via ``register_*_tools(mcp, context)`` — Task
04 wires the environment family, Task 05 adds the project family, and Task 06 the session family
(shared lifecycle + headless drive), all with no transport rework.

Transport shape (deliberate, documented in ``docs/conventions.md``):

- ``stateless_http`` + ``json_response`` — the surface is request/response and **polling only**
  (no server→client notifications, CT-18), so a buffered JSON reply per tool call suffices and a
  stateless server needs no session affinity behind the Deployment's Service.
- DNS-rebinding protection **off** — that guard defends browser-facing localhost servers; this
  adapter's client is another in-cluster pod, and the north-leg boundary is a bearer token /
  NetworkPolicy (``auth.py`` + ``docs/authorization.md``), not a Host-header check.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .auth import BearerAuthMiddleware
from .context import AdapterContext
from .tools.environment import register_env_tools
from .tools.project import register_project_tools
from .tools.session import register_session_tools

SERVER_NAME = "kubecoder-mcp"
SERVER_INSTRUCTIONS = (
    "KubeCoder MCP adapter — drive KubeCoder dev environments over the controller REST boundary. "
    "Every environment/session/project tool takes an explicit `env` identifier."
)
STREAMABLE_HTTP_PATH = "/mcp"


def build_server(context: AdapterContext) -> FastMCP:
    """Construct the FastMCP server and register every tool family bound to ``context``."""
    mcp = FastMCP(
        SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        host=context.settings.mcp_host,
        port=context.settings.mcp_port,
        streamable_http_path=STREAMABLE_HTTP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    register_env_tools(mcp, context)
    register_project_tools(mcp, context)
    register_session_tools(mcp, context)
    return mcp


def build_app(context: AdapterContext) -> Starlette:
    """The Streamable-HTTP ASGI app to serve. Installs the north-leg bearer gate iff a token is
    configured (else the operator relies on a NetworkPolicy — see ``docs/authorization.md``)."""
    app = build_server(context).streamable_http_app()
    token = context.settings.mcp_auth_token
    if token:
        app.add_middleware(BearerAuthMiddleware, token=token)
    return app
