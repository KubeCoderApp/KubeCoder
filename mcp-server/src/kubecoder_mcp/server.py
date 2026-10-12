"""Build the adapter's MCP server + its Streamable-HTTP ASGI app.

The transport is the Python ``mcp`` SDK's Streamable-HTTP server (the first Python MCP dependency in
the repo; the north-facing mirror of the worker's Go Streamable-HTTP transport). Tool families
register onto one :class:`~mcp.server.fastmcp.FastMCP` via ``register_*_tools(mcp, context)`` — the
environment, project, session, timer and file families — with no transport rework.

Transport shape (deliberate, documented in ``docs/transport.md``):

- ``stateless_http`` on, ``json_response`` **off** — every tool call is a self-contained request, so
  a stateless server needs no session affinity behind the Deployment's Service, and a ``tools/call``
  is answered as ``text/event-stream``: headers at once, SSE comment pings until the result. **A
  held call never goes silent on the wire** (D267): the idle timeouts on its path count silence, not
  total time. The surface stays **polling only** (no server→client notifications, CT-18) — a ping is
  a transport comment, not an MCP message.
- DNS-rebinding protection **off** — that guard defends browser-facing localhost servers, and the
  north-leg boundary is the inbound gate below (``docs/authorization.md``), not a Host-header check.

:func:`build_app` installs **one** inbound gate — never two stacked — chosen from the settings by
:func:`select_north_gate`:

- :attr:`NorthGate.OIDC` — the SDK's resource-server gate (``AuthSettings`` + our
  :class:`~kubecoder_mcp.token_verifier.InboundTokenVerifier`). It wraps ``/mcp`` alone, answers
  ``401 invalid_token`` naming the protected-resource metadata, and serves that metadata
  unauthenticated. The static bearer, when one is configured, rides this gate as the verifier's
  short-circuit rather than a second middleware.
- :attr:`NorthGate.STATIC_BEARER` — :class:`~kubecoder_mcp.auth.BearerAuthMiddleware` over every
  request, the shape a deployment without an authorization server runs. It is handed
  :data:`CREDENTIAL_FREE_PATHS` so the logo, the root page and the two probes answer the same way
  here as under the other two gates.
- :attr:`NorthGate.NONE` — no gate; the operator relies on a NetworkPolicy.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Any

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock
from starlette.applications import Starlette

from .auth import BearerAuthMiddleware
from .branding import PUBLIC_PATHS, SERVER_ICON, register_public_routes
from .config import OidcSettings, Settings
from .context import AdapterContext
from .health import HEALTH_PATHS, register_health_routes
from .in_flight import InFlightCalls
from .token_verifier import InboundTokenVerifier, build_jwks_http_client
from .tools.environment import register_env_tools
from .tools.file import register_file_tools
from .tools.project import register_project_tools
from .tools.session import register_session_tools
from .tools.timer import register_timer_tools

SERVER_NAME = "kubecoder-mcp"
SERVER_INSTRUCTIONS = (
    "KubeCoder MCP adapter — drive KubeCoder dev environments over the controller REST boundary. "
    "Every environment, session and project tool takes an explicit `env` identifier, except "
    "`create_environment`, which names the `repo` to create one for. The timer tools and "
    "`run_prompt` take none: a timer or a prompt run belongs to a project, named by its `repo`, "
    "and each run picks one of that project's environments."
)
STREAMABLE_HTTP_PATH = "/mcp"

# Every path the adapter answers without a credential under any gate: the public face plus the two
# probes. Only :attr:`NorthGate.STATIC_BEARER` needs telling — its middleware wraps every request.
CREDENTIAL_FREE_PATHS = PUBLIC_PATHS | frozenset(HEALTH_PATHS)


class NorthGate(StrEnum):
    """The inbound gate a running adapter installs — exactly one of these, always."""

    OIDC = "oidc"
    STATIC_BEARER = "static-bearer"
    NONE = "none"


def select_north_gate(settings: Settings) -> NorthGate:
    """The gate :func:`build_app` installs for ``settings`` (also what startup logs)."""
    if settings.oidc is not None:
        return NorthGate.OIDC
    if settings.mcp_auth_token:
        return NorthGate.STATIC_BEARER
    return NorthGate.NONE


class _AdapterMCP(FastMCP):
    """FastMCP whose every tool call runs under the process's :class:`InFlightCalls`."""

    def __init__(self, in_flight: InFlightCalls, **settings: Any) -> None:
        self._in_flight = in_flight
        super().__init__(**settings)

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        return await self._in_flight.run(super().call_tool(name, arguments))


def build_server(
    context: AdapterContext,
    *,
    auth: AuthSettings | None = None,
    token_verifier: TokenVerifier | None = None,
) -> FastMCP:
    """Construct the FastMCP server and register every tool family bound to ``context``.

    ``auth`` and ``token_verifier`` are passed together or not at all — the SDK refuses either
    alone.
    """
    mcp = _AdapterMCP(
        context.in_flight,
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        icons=[SERVER_ICON],
        token_verifier=token_verifier,
        host=context.settings.mcp_host,
        port=context.settings.mcp_port,
        streamable_http_path=STREAMABLE_HTTP_PATH,
        stateless_http=True,
        json_response=False,
        auth=auth,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    register_env_tools(mcp, context)
    register_project_tools(mcp, context)
    register_session_tools(mcp, context)
    register_timer_tools(mcp, context)
    register_file_tools(mcp, context)
    register_public_routes(mcp)
    register_health_routes(mcp)
    return mcp


def build_app(context: AdapterContext) -> Starlette:
    """The Streamable-HTTP ASGI app to serve, behind the one gate the settings select."""
    settings = context.settings
    match select_north_gate(settings):
        case NorthGate.OIDC:
            return _build_resource_server_app(context, settings.oidc)
        case NorthGate.STATIC_BEARER:
            app = build_server(context).streamable_http_app()
            app.add_middleware(
                BearerAuthMiddleware,
                token=settings.mcp_auth_token,
                public=CREDENTIAL_FREE_PATHS,
            )
            return app
        case NorthGate.NONE:
            return build_server(context).streamable_http_app()


def _build_resource_server_app(context: AdapterContext, oidc: OidcSettings) -> Starlette:
    """The OAuth 2.1 resource-server shape: the SDK gates ``/mcp`` with our verifier and serves the
    protected-resource metadata derived from ``public_url``."""
    settings = context.settings
    jwks_http = build_jwks_http_client()
    context.http_clients.append(jwks_http)  # or the teardown leaks it
    verifier = InboundTokenVerifier(
        oidc=oidc,
        allowed_subjects=settings.allowed_subjects,
        http=jwks_http,
        static_token=settings.mcp_auth_token,
    )
    auth = AuthSettings(
        # Advertised to clients; the verifier compares `iss` against the configured string itself,
        # never against this URL type's normalisation of it.
        issuer_url=oidc.issuer_url,
        # The with-path URL the client dials. The SDK inserts /.well-known/oauth-protected-resource
        # ahead of its path, serves the metadata there and names that URL in the 401.
        resource_server_url=oidc.public_url,
        # The one scope the metadata advertises as `scopes_supported` and the SDK's gate requires
        # on every token. A hosted connector requests what the resource advertises; told nothing,
        # it asks the authorization server for every scope it lists, which most servers refuse.
        required_scopes=[oidc.scope],
    )
    return build_server(context, auth=auth, token_verifier=verifier).streamable_http_app()
