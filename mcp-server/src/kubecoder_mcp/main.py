"""Entrypoint: load settings, wire the runtime, and serve the Streamable-HTTP MCP surface.

The adapter is useless without its surface-① client credential, so a missing
``KUBECODER_CLIENT_TOKEN`` is a **fail-fast** at startup (a clear message, not a runtime surprise on
the first tool call).
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys

import uvicorn
from sse_starlette.sse import AppStatus
from starlette.applications import Starlette
from uvicorn.main import STARTUP_FAILURE

from .config import Settings, load_settings
from .context import AdapterContext, build_context
from .in_flight import InFlightCalls
from .server import build_app, select_north_gate

logger = logging.getLogger(__name__)

# The ceiling on uvicorn's graceful shutdown — the controller's bound (its main.py). The drain
# waits for every open connection to close, and a client's held-open ``GET /mcp`` stream does not
# close from this end, so unbounded it keeps a signalled pod up until Kubernetes kills it. It must
# stay inside the pod's termination grace period — the chart sets none, so Kubernetes' 30s default.
GRACEFUL_SHUTDOWN_TIMEOUT = 10

# A tool call still running this long into shutdown answers the shutdown tool error in place of its
# result. It must stay under GRACEFUL_SHUTDOWN_TIMEOUT: at that bound uvicorn cancels what is left,
# and a stream cancelled before its answer leaves the client waiting out its own per-call timeout.
CALL_DRAIN_SECONDS = 5


class _DrainingServer(uvicorn.Server):
    """uvicorn's server, cutting the tool calls still in flight :data:`CALL_DRAIN_SECONDS` into its
    shutdown."""

    def __init__(self, config: uvicorn.Config, in_flight: InFlightCalls) -> None:
        super().__init__(config)
        self._in_flight = in_flight

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        asyncio.get_running_loop().call_later(CALL_DRAIN_SECONDS, self._in_flight.cut)
        await super().shutdown(sockets)


def build_uvicorn_server(app: Starlette, context: AdapterContext) -> uvicorn.Server:
    """The server :func:`main` runs."""
    # Left on, sse_starlette ends every event stream within half a second of SIGTERM, before its
    # answer.
    AppStatus.disable_automatic_graceful_drain()
    config = uvicorn.Config(
        app,
        host=context.settings.mcp_host,
        port=context.settings.mcp_port,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    return _DrainingServer(config, context.in_flight)


class MissingClientTokenError(RuntimeError):
    """Raised at startup when the adapter's surface-① client credential is not configured."""

    def __init__(self) -> None:
        super().__init__(
            "KUBECODER_CLIENT_TOKEN is not set — the MCP adapter cannot call the controller "
            "(surface ①) without its own client credential. Provide the "
            "kubecoder-client-token-mcp Secret and restart."
        )


def _require_client_token(settings: Settings) -> None:
    if not settings.client_token:
        raise MissingClientTokenError


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    _require_client_token(settings)
    context = build_context(settings)
    app = build_app(context)
    logger.info(
        "mcp adapter config loaded: controller=%s, client-token=set, north-gate=%s, "
        "oidc-scope=%s, static-bearer=%s, bind=%s:%d",
        settings.controller_url,
        select_north_gate(settings).value,
        settings.oidc.scope if settings.oidc else "unset",
        "set" if settings.mcp_auth_token else "unset",
        settings.mcp_host,
        settings.mcp_port,
    )
    server = build_uvicorn_server(app, context)
    server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
