"""Bearer-token auth for the controller REST API (surface ①).

The bot (and, later, an MCP adapter) calls the controller with
``Authorization: Bearer <api-token>`` — the ESO-materialised ``kubecoder-api-token``,
projected as ``KUBECODER_API_TOKEN``. Missing/invalid token → 401. The health probes
(``/healthz``, ``/readyz``) are unauthenticated.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable

from fastapi import Header

from kubecoder_contracts import ProblemType

from .errors import ProblemException


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def make_token_dependency(expected_token: str | None) -> Callable[[str | None], None]:
    """Build a FastAPI dependency that enforces the surface ① API token."""

    def require_token(authorization: str | None = Header(default=None)) -> None:
        token = _bearer(authorization)
        # constant-time compare; also reject when no token is configured at all.
        if not expected_token or not token or not secrets.compare_digest(token, expected_token):
            raise ProblemException(
                401,
                ProblemType.unauthenticated,
                "Missing or invalid API token",
            )

    return require_token
