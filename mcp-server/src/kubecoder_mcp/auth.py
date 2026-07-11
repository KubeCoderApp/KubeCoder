"""The optional north-leg inbound-auth gate (the flagged authorization boundary — see
``docs/authorization.md``).

Unlike the in-pod worker MCP server — which is protected by a **loopback bind** (127.0.0.1) because
its client is the same pod — this adapter's client is a *different* pod (the out-of-scope
scheduler's Claude session), so a loopback boundary does not apply. The full scheme (an ESO leaf,
rotation, a NetworkPolicy) is an operator deploy decision; this module is only the **config knob**:
when ``KUBECODER_MCP_AUTH_TOKEN`` is set, every inbound request must carry
``Authorization: Bearer <token>`` or gets a ``401``. When it is unset the gate is a no-op (the
operator is relying on a NetworkPolicy instead) and this middleware is not installed.
"""

from __future__ import annotations

import hmac

from starlette.types import ASGIApp, Receive, Scope, Send

_UNAUTHORIZED = b'{"error":"unauthorized"}'


class BearerAuthMiddleware:
    """ASGI middleware enforcing a static inbound bearer on every HTTP request."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._authorized(scope):
            await self._app(scope, receive, send)
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _UNAUTHORIZED})

    def _authorized(self, scope: Scope) -> bool:
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value.decode("latin-1")
                prefix = "Bearer "
                if header.startswith(prefix):
                    return hmac.compare_digest(header[len(prefix) :], self._token)
                return False
        return False
