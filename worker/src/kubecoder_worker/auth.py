"""Per-env bearer-token auth for the worker control API (D004).

The controller reaches the worker on the pod IP with ``Authorization: Bearer <per-env
control token>``; the token lives in the per-env Secret and is projected as
``KUBECODER_CONTROL_TOKEN``. Missing/invalid/another-env's token → 401. The probes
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
    """Build a FastAPI dependency that enforces the per-env control token."""

    def require_token(authorization: str | None = Header(default=None)) -> None:
        token = _bearer(authorization)
        # constant-time compare; also reject when no token is configured at all.
        if not expected_token or not token or not secrets.compare_digest(token, expected_token):
            raise ProblemException(
                401,
                ProblemType.unauthenticated,
                "Missing or invalid control token",
            )

    return require_token
