"""The adapter's public face: the KubeCoder logo and the one-line root page.

Four surfaces carry the same logo, the set a hosted connector looks in: the MCP handshake's
``serverInfo`` icon, ``/favicon.png``, ``/favicon.ico``, and the ``<link rel="icon">`` element of
the minimal page at ``/``.

The icon carries the image **inline** as a ``data:`` URI rather than a link: the adapter knows its
own public address only under :attr:`~kubecoder_mcp.server.NorthGate.OIDC`
(``KUBECODER_MCP_PUBLIC_URL``), and one code path serves every gate.

The logo is committed once, at the repo root, and reaches this package through a relative symlink
under ``assets/`` (``mcp-server/pyproject.toml`` packages the dereferenced bytes into the wheel).
Reading it through :mod:`importlib.resources` rather than the filesystem layout is what resolves
identically in the wheel-installed image and in the editable workspace install the suite runs
against — a path relative to the repo root resolves in neither.

None of the three routes takes a credential under any gate: under
:attr:`~kubecoder_mcp.server.NorthGate.OIDC` the SDK gates ``/mcp`` alone, and under
:attr:`~kubecoder_mcp.server.NorthGate.STATIC_BEARER`
:class:`~kubecoder_mcp.auth.BearerAuthMiddleware` is handed them, among
:data:`~kubecoder_mcp.server.CREDENTIAL_FREE_PATHS`, to skip.
"""

from __future__ import annotations

import base64
from importlib.resources import files

from mcp.server.fastmcp import FastMCP
from mcp.types import Icon
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

LOGO_MEDIA_TYPE = "image/png"
LOGO_SIZE = "256x256"

LOGO_BYTES = (files("kubecoder_mcp") / "assets" / "kubecoder.png").read_bytes()
LOGO_DATA_URI = f"data:{LOGO_MEDIA_TYPE};base64,{base64.b64encode(LOGO_BYTES).decode('ascii')}"

SERVER_ICON = Icon(src=LOGO_DATA_URI, mimeType=LOGO_MEDIA_TYPE, sizes=[LOGO_SIZE])

ROOT_PATH = "/"
FAVICON_PATHS = ("/favicon.png", "/favicon.ico")
PUBLIC_PATHS = frozenset((ROOT_PATH, *FAVICON_PATHS))

ROOT_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<link rel="icon" type="image/png" href="favicon.png" />
<title>KubeCoder MCP connector</title>
</head>
<body><h1>KubeCoder MCP connector</h1></body>
</html>
"""


async def _root(request: Request) -> Response:
    return HTMLResponse(ROOT_PAGE)


async def _favicon(request: Request) -> Response:
    """Both paths serve the one PNG the repo holds; the media type describes the bytes, not the
    path."""
    return Response(LOGO_BYTES, media_type=LOGO_MEDIA_TYPE)


def register_public_routes(mcp: FastMCP) -> None:
    """Register the root page and both favicon paths on ``mcp``.

    ``FastMCP.custom_route`` appends its routes beside the auth-wrapped ``/mcp`` route rather than
    under it, so they carry no authorization requirement of the SDK's making.
    """
    mcp.custom_route(ROOT_PATH, methods=["GET"])(_root)
    for path in FAVICON_PATHS:
        mcp.custom_route(path, methods=["GET"])(_favicon)
