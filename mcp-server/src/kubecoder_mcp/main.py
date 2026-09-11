"""Entrypoint: load settings, wire the runtime, and serve the Streamable-HTTP MCP surface.

The adapter is useless without its surface-① client credential, so a missing
``KUBECODER_CLIENT_TOKEN`` is a **fail-fast** at startup (a clear message, not a runtime surprise on
the first tool call).
"""

from __future__ import annotations

import logging

import uvicorn

from .config import Settings, load_settings
from .context import build_context
from .server import build_app, select_north_gate

logger = logging.getLogger(__name__)

# The ceiling on uvicorn's graceful shutdown — the controller's bound (its main.py). The drain
# waits for every open connection to close, and a client's held-open ``GET /mcp`` stream does not
# close from this end, so unbounded it keeps a signalled pod up until Kubernetes kills it. It must
# stay inside the pod's termination grace period — the chart sets none, so Kubernetes' 30s default.
GRACEFUL_SHUTDOWN_TIMEOUT = 10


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
    uvicorn.run(
        app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )


if __name__ == "__main__":
    main()
