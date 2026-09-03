"""The north leg's single authorization decision (see ``docs/authorization.md``).

One :class:`InboundTokenVerifier` answers for every principal the adapter admits, in the order it
checks them:

1. **The static bearer** — the permanent credential of unattended in-cluster consumers, which
   cannot drive an interactive browser flow. It short-circuits *ahead of any key-set work*, through
   the same :func:`~kubecoder_mcp.auth.token_matches` compare the standalone middleware uses, so an
   unreachable issuer or a cold key cache never blocks it. It is a different principal from a JWT
   subject and is not subject to the allow-list.
2. **A JWT the configured issuer signed** — validated against the issuer's published signing keys
   (signature, an asymmetric algorithm, ``iss``, ``aud`` and expiry), and admitted only when its
   ``sub`` is on the allow-list. An empty allow-list admits no JWT at all.

Which authorization server issues those tokens, and how a client is registered in it, is operator
configuration the adapter does not own: it reads an issuer, a key-set URL and an audience and does
standard JWT validation against them.

**The key set is the adapter's own, not PyJWT's.** ``jwt.PyJWKClient`` refetches the whole set on
every unknown ``kid``, unthrottled, over blocking ``urllib``; on an internet-facing listener anyone
can send ``Bearer <JWT with kid=garbage>`` without holding a credential, so that is one outbound
fetch per unauthenticated request. Here the set is fetched with ``httpx``, cached for
:data:`JWKS_CACHE_TTL_SECONDS`, and refetched at most once per
:data:`JWKS_MIN_REFETCH_INTERVAL_SECONDS` — a miss inside that interval joins the fetch already
running, and is a refusal rather than a fetch when there is none.
Every failure path refuses: :meth:`InboundTokenVerifier.verify_token` returns ``None`` rather than
raising, and nothing prefetches at startup.

**No token value is ever logged**, on any path.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Collection

import httpx
import jwt
from jwt import PyJWK, PyJWKSet
from mcp.server.auth.provider import AccessToken

from .auth import token_matches
from .config import OidcSettings

logger = logging.getLogger(__name__)

# Asymmetric only, and never `none`. A JWKS is public, so accepting any HS* algorithm would let a
# caller sign its own token with the published key material and have it verify (key confusion).
ALLOWED_ALGORITHMS: tuple[str, ...] = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
)

# Clock-skew tolerance on `exp`/`iat`/`nbf`.
LEEWAY_SECONDS = 30

# How long a fetched key set is served before a miss may refetch it.
JWKS_CACHE_TTL_SECONDS = 300.0

# The floor between two outbound key-set fetches. An unauthenticated flood of unknown-`kid` JWTs
# therefore costs at most one fetch per interval, whatever its rate.
JWKS_MIN_REFETCH_INTERVAL_SECONDS = 60.0

# The key-set fetch must fail fast: the `async` verifier serves nothing while it is outstanding.
JWKS_TIMEOUT = httpx.Timeout(connect=2.0, read=3.0, write=2.0, pool=2.0)

# The identity the static bearer resolves to. It names a credential, not a registered OAuth client.
STATIC_BEARER_CLIENT_ID = "kubecoder-static-bearer"


def build_jwks_http_client() -> httpx.AsyncClient:
    """The verifier's outbound client for the key-set URL, on :data:`JWKS_TIMEOUT`."""
    return httpx.AsyncClient(timeout=JWKS_TIMEOUT)


class _JwksCache:
    """The issuer's signing keys: cached with a TTL, refetched at most once per interval, and one
    fetch at a time — concurrent misses share the outstanding one."""

    def __init__(
        self,
        url: str,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float],
        ttl_seconds: float = JWKS_CACHE_TTL_SECONDS,
        min_refetch_interval_seconds: float = JWKS_MIN_REFETCH_INTERVAL_SECONDS,
    ) -> None:
        self._url = url
        self._http = http
        self._clock = clock
        self._ttl = ttl_seconds
        self._min_refetch_interval = min_refetch_interval_seconds
        self._cached: tuple[float, dict[str, PyJWK]] | None = None
        self._last_fetch_at: float | None = None
        self._in_flight: asyncio.Task[dict[str, PyJWK] | None] | None = None

    async def signing_key(self, kid: str) -> PyJWK | None:
        """The key named by ``kid``, or ``None`` — which the caller turns into a refusal."""
        fresh = self._fresh_keys(self._clock())
        if fresh is not None and kid in fresh:
            return fresh[kid]
        # A miss: either the key is new (rotation) or the `kid` is invented. Both land here, so the
        # refetch below is what the throttle protects.
        keys = await self._refetch()
        return None if keys is None else keys.get(kid)

    def _fresh_keys(self, now: float) -> dict[str, PyJWK] | None:
        if self._cached is None:
            return None
        fetched_at, keys = self._cached
        return keys if now - fetched_at < self._ttl else None

    async def _refetch(self) -> dict[str, PyJWK] | None:
        if self._in_flight is not None:
            # The throttle governs how often a fetch *starts*, never whether a miss may wait for
            # one already running: this miss reads the outstanding fetch's result, success or
            # failure. `shield` keeps a waiter whose caller is cancelled from cancelling the fetch
            # its fellow waiters are on.
            return await asyncio.shield(self._in_flight)
        now = self._clock()
        if (
            self._last_fetch_at is not None
            and now - self._last_fetch_at < self._min_refetch_interval
        ):
            return None
        self._last_fetch_at = now
        self._in_flight = asyncio.create_task(self._fetch(now))
        return await asyncio.shield(self._in_flight)

    async def _fetch(self, started_at: float) -> dict[str, PyJWK] | None:
        try:
            response = await self._http.get(self._url)
            response.raise_for_status()
            document = response.json()
            if not isinstance(document, dict):
                raise ValueError("the key-set document is not a JSON object")
            key_set = PyJWKSet.from_dict(document)
        except (httpx.HTTPError, jwt.PyJWTError, ValueError) as exc:
            logger.warning(
                "north leg: signing keys unreachable (%s: %s) — JWTs are refused until a fetch "
                "succeeds; the static bearer is unaffected",
                type(exc).__name__,
                exc,
            )
            return None
        else:
            keys = {key.key_id: key for key in key_set.keys if key.key_id}
            self._cached = (started_at, keys)
            logger.info("north leg: fetched %d signing key(s) from the issuer", len(keys))
            return keys
        finally:
            # Cleared by the fetch itself, so `_in_flight` names a fetch that is running whatever
            # became of the caller that started it.
            self._in_flight = None


class InboundTokenVerifier:
    """Implements the SDK's ``mcp.server.auth.provider.TokenVerifier`` protocol."""

    def __init__(
        self,
        *,
        oidc: OidcSettings,
        allowed_subjects: Collection[str],
        http: httpx.AsyncClient,
        static_token: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._oidc = oidc
        self._allowed_subjects = frozenset(allowed_subjects)
        self._static_token = static_token
        self._jwks = _JwksCache(oidc.jwks_url, http, clock=clock)

    async def verify_token(self, token: str) -> AccessToken | None:
        """The presented bearer's principal, or ``None`` for every refusal. Never raises."""
        if self._static_token and token_matches(token, self._static_token):
            logger.info(
                "north leg: admitted the static bearer (client %s)", STATIC_BEARER_CLIENT_ID
            )
            # The SDK's gate requires the configured scope of every principal. Nobody issues the
            # static bearer, so it carries the scope by construction rather than by grant.
            scopes = [self._oidc.scope] if self._oidc.scope else []
            return AccessToken(token=token, client_id=STATIC_BEARER_CLIENT_ID, scopes=scopes)
        return await self._verify_jwt(token)

    async def _verify_jwt(self, token: str) -> AccessToken | None:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            logger.info("north leg: refused a bearer that is neither the static token nor a JWT")
            return None

        algorithm = header.get("alg")
        if algorithm not in ALLOWED_ALGORITHMS:
            logger.info("north leg: refused a JWT — algorithm %r is not accepted", algorithm)
            return None
        kid = header.get("kid")
        if not kid:
            logger.info("north leg: refused a JWT — no `kid` naming the key that signed it")
            return None
        key = await self._jwks.signing_key(kid)
        if key is None:
            logger.info("north leg: refused a JWT — no signing key for kid %r", kid)
            return None

        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(ALLOWED_ALGORITHMS),
                # The issuer string exactly as configured — never a URL type's normalisation of it.
                issuer=self._oidc.issuer_url,
                audience=self._oidc.audience,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            logger.info("north leg: refused a JWT — %s", exc)
            return None

        subject = claims["sub"]
        if subject not in self._allowed_subjects:
            logger.info("north leg: refused a JWT — subject %r is not allow-listed", subject)
            return None
        # RFC 9068 names `client_id`; issuers that predate it emit `azp` instead.
        client_id = claims.get("client_id") or claims.get("azp")
        if not client_id:
            logger.info(
                "north leg: refused a JWT for subject %r — it carries neither `client_id` nor "
                "`azp`, so the client it was issued to is unknown",
                subject,
            )
            return None

        scope = claims.get("scope")
        logger.info("north leg: admitted subject %s (client %s)", subject, client_id)
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scope.split() if isinstance(scope, str) else [],
            subject=subject,
            expires_at=int(claims["exp"]),
            claims=claims,
        )
