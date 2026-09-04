"""The north leg's static inbound bearer (see ``docs/authorization.md``).

Unlike the in-pod worker MCP server — which is protected by a **loopback bind** (127.0.0.1) because
its client is the same pod — this adapter's clients reach it over the network, so a loopback
boundary does not apply. ``KUBECODER_MCP_AUTH_TOKEN`` set ⇒ a presented
``Authorization: Bearer <token>`` that matches is admitted; unset ⇒ no static bearer is accepted
and this middleware is not installed. It wraps **every** path, so a path that must answer without
a credential is handed in at the install site (:func:`~kubecoder_mcp.server.build_app`).

:func:`token_matches` is the one place the static credential is compared, whichever gate holds the
request.
"""

from __future__ import annotations

import hmac

from starlette.types import ASGIApp, Receive, Scope, Send

_UNAUTHORIZED = b'{"error":"unauthorized"}'
_BEARER_PREFIX = "Bearer "


def token_matches(presented: str, configured: str) -> bool:
    """Constant-time compare of a presented bearer against the configured static token.

    Compares **bytes**: ``hmac.compare_digest`` raises ``TypeError`` for ``str`` arguments outside
    ASCII, and an internet-facing listener is sent arbitrary header bytes.
    """
    return hmac.compare_digest(presented.encode("utf-8"), configured.encode("utf-8"))


class BearerAuthMiddleware:
    """ASGI middleware enforcing the static inbound bearer on every HTTP request but ``public``.

    ``public`` holds the paths that answer without a credential whichever gate a deployment picked;
    everything else is refused without a matching bearer.
    """

    def __init__(self, app: ASGIApp, token: str, public: frozenset[str]) -> None:
        self._app = app
        self._token = token
        self._public = public

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self._public or self._authorized(scope):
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
                header = value.decode("latin-1")  # lossless: any header byte decodes
                if header.startswith(_BEARER_PREFIX):
                    return token_matches(header[len(_BEARER_PREFIX) :], self._token)
                return False
        return False
