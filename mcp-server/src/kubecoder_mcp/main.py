"""Entrypoint: load settings, wire the runtime, and serve the Streamable-HTTP MCP surface.

The adapter is useless without its surface-① operator bearer, so a missing ``KUBECODER_API_TOKEN``
is a **fail-fast** at startup (a clear message, not a runtime surprise on the first tool call).
"""

from __future__ import annotations

import logging

import uvicorn

from .config import Settings, load_settings
from .context import build_context
from .server import build_app

logger = logging.getLogger(__name__)


class MissingApiTokenError(RuntimeError):
    """Raised at startup when the surface-① operator bearer is not configured."""

    def __init__(self) -> None:
        super().__init__(
            "KUBECODER_API_TOKEN is not set — the MCP adapter cannot call the controller (surface "
            "①) without the operator bearer. Provide the kubecoder-api-token Secret (the same "
            "token the bot uses) and restart."
        )


def _require_api_token(settings: Settings) -> None:
    if not settings.api_token:
        raise MissingApiTokenError


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    _require_api_token(settings)
    context = build_context(settings)
    app = build_app(context)
    logger.info(
        "mcp adapter config loaded: controller=%s, api-token=set, north-auth=%s, bind=%s:%d",
        settings.controller_url,
        "enabled" if settings.mcp_auth_token else "disabled",
        settings.mcp_host,
        settings.mcp_port,
    )
    uvicorn.run(app, host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
