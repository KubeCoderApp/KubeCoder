"""The adapter's two Kubernetes probes: ``GET /healthz`` and ``GET /readyz``.

The paths ``docs/api/README.md`` states every service exposes, so a probe, a monitor or an uptime
check aimed at either gets an answer here too. Both answer the same bare success and neither takes a
credential under any gate, as :mod:`~kubecoder_mcp.branding`'s public face does not.

Readiness reaches the controller for nothing. The controller rolls under ``Recreate`` (D141), so a
readiness that depended on it would pull the adapter out of its Service on every controller deploy,
taking fleet reach from every granted environment for the length of the roll. What is left to prove
is that uvicorn is bound and serving this app, which liveness proves identically — hence one handler
on both paths.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

HEALTHZ_PATH = "/healthz"
READYZ_PATH = "/readyz"
HEALTH_PATHS = (HEALTHZ_PATH, READYZ_PATH)


async def _ok(request: Request) -> Response:
    return JSONResponse({"status": "ok"})


def register_health_routes(mcp: FastMCP) -> None:
    """Register both probe paths on ``mcp``.

    ``FastMCP.custom_route`` appends its routes beside the auth-wrapped ``/mcp`` route rather than
    under it, so neither carries an authorization requirement of the SDK's making.
    """
    for path in HEALTH_PATHS:
        mcp.custom_route(path, methods=["GET"])(_ok)
