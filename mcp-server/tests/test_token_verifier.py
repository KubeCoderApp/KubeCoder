"""The north leg's authorization decision — the static bearer, JWT validation, the allow-list.

The key material is **real**: an RSA key pair generated here signs the tokens and its public half is
published as the key-set document, so signature verification actually runs. Only the network under
the fetch is stubbed, at the ``httpx`` boundary the controller client's tests stub
(``docs/testing.md``). The clock is injected so the TTL and the refetch throttle are exercised
without sleeping.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import replace
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp.server.auth.provider import AccessToken

from kubecoder_mcp.config import OidcSettings
from kubecoder_mcp.token_verifier import (
    ALLOWED_ALGORITHMS,
    JWKS_CACHE_TTL_SECONDS,
    JWKS_MIN_REFETCH_INTERVAL_SECONDS,
    LEEWAY_SECONDS,
    STATIC_BEARER_CLIENT_ID,
    InboundTokenVerifier,
    build_jwks_http_client,
)

ISSUER = "https://issuer.test/tokens"
JWKS_URL = "https://issuer.test/tokens/keys"
AUDIENCE = "https://kubecoder-mcp.test/mcp"
SUBJECT = "operator-subject"
KID = "signing-key-1"

OIDC = OidcSettings(issuer_url=ISSUER, jwks_url=JWKS_URL, audience=AUDIENCE, public_url=AUDIENCE)

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _public_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def jwks_document(key: rsa.RSAPrivateKey = _KEY, kid: str = KID) -> dict[str, Any]:
    """The issuer's published key set, built from the real public half of ``key``."""
    entry = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    entry.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return {"keys": [entry]}


_ABSENT = object()


def claims(**overrides: Any) -> dict[str, Any]:
    """A valid access-token claim set; pass ``_ABSENT`` to drop a claim."""
    now = int(time.time())
    body: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": SUBJECT,
        "exp": now + 300,
        "iat": now,
        "client_id": "connector-client",
        "scope": "openid profile",
    }
    body.update(overrides)
    return {name: value for name, value in body.items() if value is not _ABSENT}


def sign(body: dict[str, Any], *, key: rsa.RSAPrivateKey = _KEY, kid: str = KID) -> str:
    return jwt.encode(body, _pem(key), algorithm="RS256", headers={"kid": kid})


def _segment(value: dict[str, Any]) -> bytes:
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def sign_hs256(body: dict[str, Any], secret: bytes, *, kid: str = KID) -> str:
    """An HS256 token whose HMAC secret is ``secret`` — the key-confusion attack against a public
    key set. PyJWT refuses to *build* this (it rejects PEM material as an HMAC secret), so the
    signature is assembled by hand; the adapter must still refuse it."""
    signing_input = _segment({"alg": "HS256", "typ": "JWT", "kid": kid}) + b"." + _segment(body)
    signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def sign_none(body: dict[str, Any], *, kid: str = KID) -> str:
    signing_input = _segment({"alg": "none", "typ": "JWT", "kid": kid}) + b"." + _segment(body)
    return (signing_input + b".").decode()


class JwksEndpoint:
    """A stubbed key-set endpoint that records every fetch it served."""

    def __init__(self, document: Any = None, *, error: Exception | None = None, status: int = 200):
        self.document = jwks_document() if document is None else document
        self.error = error
        self.status = status
        self.fetches = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.fetches += 1
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, json=self.document)


class Clock:
    """A hand-wound monotonic clock."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_verifier(
    *,
    endpoint: JwksEndpoint | None = None,
    allowed_subjects: tuple[str, ...] = (SUBJECT,),
    static_token: str | None = None,
    clock: Clock | None = None,
    oidc: OidcSettings = OIDC,
) -> tuple[InboundTokenVerifier, JwksEndpoint]:
    endpoint = endpoint or JwksEndpoint()
    verifier = InboundTokenVerifier(
        oidc=oidc,
        allowed_subjects=allowed_subjects,
        http=httpx.AsyncClient(transport=httpx.MockTransport(endpoint)),
        static_token=static_token,
        clock=clock or Clock(),
    )
    return verifier, endpoint


def verify(verifier: InboundTokenVerifier, token: str) -> AccessToken | None:
    return asyncio.run(verifier.verify_token(token))


# --- the happy path + claim mapping (R1) ------------------------------------------------


def test_admits_a_valid_jwt_and_maps_its_claims() -> None:
    body = claims()
    verifier, endpoint = make_verifier()

    admitted = verify(verifier, sign(body))

    assert isinstance(admitted, AccessToken)
    assert admitted.subject == SUBJECT
    assert admitted.client_id == "connector-client"
    assert admitted.scopes == ["openid", "profile"]
    assert admitted.expires_at == body["exp"]
    assert endpoint.fetches == 1


def test_client_id_falls_back_to_azp() -> None:
    verifier, _ = make_verifier()
    admitted = verify(verifier, sign(claims(client_id=_ABSENT, azp="legacy-client")))
    assert admitted is not None
    assert admitted.client_id == "legacy-client"


def test_refuses_a_jwt_carrying_neither_client_id_nor_azp() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(client_id=_ABSENT))) is None


def test_no_scope_claim_yields_no_scopes() -> None:
    verifier, _ = make_verifier()
    admitted = verify(verifier, sign(claims(scope=_ABSENT)))
    assert admitted is not None
    assert admitted.scopes == []


# --- the algorithm allow-list (R1) ------------------------------------------------------


def test_allowed_algorithms_are_asymmetric_only() -> None:
    assert ALLOWED_ALGORITHMS  # a design pin: this list is the key-confusion defence
    assert not [alg for alg in ALLOWED_ALGORITHMS if not alg.startswith(("RS", "PS", "ES"))]


def test_refuses_hs256_signed_with_the_published_key_material() -> None:
    """Key confusion: the attacker HMACs with the public key the key set publishes."""
    verifier, endpoint = make_verifier()
    forged = sign_hs256(claims(), _public_pem(_KEY))

    assert verify(verifier, forged) is None
    assert endpoint.fetches == 0  # refused before any key-set work


def test_refuses_the_none_algorithm() -> None:
    verifier, endpoint = make_verifier()
    assert verify(verifier, sign_none(claims())) is None
    assert endpoint.fetches == 0


def test_refuses_a_signature_from_another_key() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(), key=_OTHER_KEY)) is None


def test_refuses_a_jwt_without_a_kid() -> None:
    verifier, endpoint = make_verifier()
    token = jwt.encode(claims(), _pem(_KEY), algorithm="RS256")
    assert verify(verifier, token) is None
    assert endpoint.fetches == 0


def test_refuses_a_bearer_that_is_not_a_jwt() -> None:
    verifier, endpoint = make_verifier()
    assert verify(verifier, "not-a-token") is None
    assert verify(verifier, "Bearer s3crét \xff") is None
    assert endpoint.fetches == 0


# --- iss / aud / exp (R1) ---------------------------------------------------------------


def test_refuses_another_issuer() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(iss="https://issuer.test/other"))) is None


def test_compares_the_issuer_string_as_configured() -> None:
    """The configured issuer has no trailing slash; a URL type's normalisation would add one and
    reject every token the issuer actually mints."""
    assert not ISSUER.endswith("/")
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims())) is not None
    assert verify(verifier, sign(claims(iss=ISSUER + "/"))) is None


def test_refuses_a_wrong_audience() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(aud="https://elsewhere.test/mcp"))) is None


def test_refuses_a_token_with_no_audience() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(aud=_ABSENT))) is None


def test_admits_an_audience_array_containing_the_configured_resource() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(aud=[AUDIENCE, "https://other.test"]))) is not None


def test_refuses_an_expired_token() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(exp=int(time.time()) - 3600))) is None


def test_leeway_is_at_most_thirty_seconds() -> None:
    assert LEEWAY_SECONDS <= 30
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(exp=int(time.time()) - 45))) is None


def test_refuses_a_token_without_an_expiry() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(exp=_ABSENT))) is None


# --- the subject allow-list (R8) --------------------------------------------------------


def test_refuses_a_subject_that_is_not_listed() -> None:
    verifier, _ = make_verifier(allowed_subjects=("someone-else",))
    assert verify(verifier, sign(claims())) is None


def test_an_empty_allow_list_refuses_every_jwt() -> None:
    verifier, _ = make_verifier(allowed_subjects=())
    assert verify(verifier, sign(claims())) is None


def test_refuses_a_token_without_a_subject() -> None:
    verifier, _ = make_verifier()
    assert verify(verifier, sign(claims(sub=_ABSENT))) is None


# --- the static bearer short-circuit (R2) -----------------------------------------------


def test_admits_the_static_bearer_without_touching_the_key_set() -> None:
    verifier, endpoint = make_verifier(static_token="s3cret")

    admitted = verify(verifier, "s3cret")

    assert admitted is not None
    assert admitted.client_id == STATIC_BEARER_CLIENT_ID
    assert admitted.scopes == []
    assert admitted.subject is None
    assert endpoint.fetches == 0


def test_the_static_bearer_carries_the_configured_scope() -> None:
    """The SDK's gate requires the configured scope of every principal; nobody issues the static
    bearer, so the verifier stamps the scope on it by construction."""
    verifier, _ = make_verifier(oidc=replace(OIDC, scope="kubecoder-mcp"), static_token="s3cret")

    admitted = verify(verifier, "s3cret")

    assert admitted is not None
    assert admitted.scopes == ["kubecoder-mcp"]


def test_the_static_bearer_survives_an_unreachable_issuer() -> None:
    endpoint = JwksEndpoint(error=httpx.ConnectError("issuer down"))
    verifier, _ = make_verifier(endpoint=endpoint, static_token="s3cret")

    assert verify(verifier, "s3cret") is not None
    assert endpoint.fetches == 0


def test_the_static_bearer_is_not_subject_to_the_allow_list() -> None:
    verifier, _ = make_verifier(allowed_subjects=(), static_token="s3cret")
    assert verify(verifier, "s3cret") is not None


def test_a_wrong_static_bearer_falls_through_to_the_jwt_path() -> None:
    verifier, _ = make_verifier(static_token="s3cret")
    assert verify(verifier, "nope") is None
    assert verify(verifier, sign(claims())) is not None


def test_no_static_bearer_configured_admits_nothing_on_that_path() -> None:
    verifier, _ = make_verifier(static_token=None)
    assert verify(verifier, "") is None


# --- key-set caching, the throttle and failing closed (R7) ------------------------------


def test_a_second_token_reuses_the_cached_key_set() -> None:
    verifier, endpoint = make_verifier()
    assert verify(verifier, sign(claims())) is not None
    assert verify(verifier, sign(claims())) is not None
    assert endpoint.fetches == 1


def test_a_kid_flood_costs_one_fetch_per_interval() -> None:
    clock = Clock()
    verifier, endpoint = make_verifier(clock=clock)

    for index in range(25):
        assert verify(verifier, sign(claims(), kid=f"garbage-{index}")) is None
    assert endpoint.fetches == 1

    clock.advance(JWKS_MIN_REFETCH_INTERVAL_SECONDS + 1)
    assert verify(verifier, sign(claims(), kid="garbage-again")) is None
    assert endpoint.fetches == 2


def test_a_rotated_key_is_picked_up_after_the_throttle_interval() -> None:
    clock = Clock()
    endpoint = JwksEndpoint()
    verifier, _ = make_verifier(endpoint=endpoint, clock=clock)
    assert verify(verifier, sign(claims())) is not None

    endpoint.document = jwks_document(key=_OTHER_KEY, kid="signing-key-2")
    rotated = sign(claims(), key=_OTHER_KEY, kid="signing-key-2")

    assert verify(verifier, rotated) is None  # throttled: the miss is a refusal, not a fetch
    clock.advance(JWKS_MIN_REFETCH_INTERVAL_SECONDS + 1)
    assert verify(verifier, rotated) is not None
    assert endpoint.fetches == 2


def test_an_unreachable_issuer_refuses_jwts_without_raising() -> None:
    endpoint = JwksEndpoint(error=httpx.ConnectError("issuer down"))
    verifier, _ = make_verifier(endpoint=endpoint)

    assert verify(verifier, sign(claims())) is None
    assert verify(verifier, sign(claims())) is None
    assert endpoint.fetches == 1  # the failed attempt is throttled like a successful one


def test_a_non_200_key_set_response_refuses_jwts() -> None:
    endpoint = JwksEndpoint(status=503)
    verifier, _ = make_verifier(endpoint=endpoint)
    assert verify(verifier, sign(claims())) is None


def test_a_key_set_document_that_is_not_an_object_refuses_jwts() -> None:
    endpoint = JwksEndpoint(document=["not", "a", "key set"])
    verifier, _ = make_verifier(endpoint=endpoint)
    assert verify(verifier, sign(claims())) is None


def test_a_cached_key_set_is_refetched_once_its_ttl_expires() -> None:
    """Without the TTL the process would serve its first key set forever, so a key the issuer
    retired would stay accepted for the process's lifetime."""
    clock = Clock()
    verifier, endpoint = make_verifier(clock=clock)
    assert verify(verifier, sign(claims())) is not None
    assert endpoint.fetches == 1

    clock.advance(JWKS_CACHE_TTL_SECONDS + 1)

    assert verify(verifier, sign(claims())) is not None
    assert endpoint.fetches == 2


def test_a_stale_key_set_is_never_served() -> None:
    """Past the TTL the cached set is gone whatever the throttle then decides: a miss the throttle
    forbids refetching is a refusal, not a fall back to the keys already held."""
    clock = Clock()
    endpoint = JwksEndpoint()
    verifier, _ = make_verifier(endpoint=endpoint, clock=clock)
    assert verify(verifier, sign(claims())) is not None

    endpoint.error = httpx.ConnectError("issuer down")
    clock.advance(JWKS_CACHE_TTL_SECONDS + 1)
    assert verify(verifier, sign(claims())) is None  # the refetch the expiry forced failed
    assert endpoint.fetches == 2

    clock.advance(1)
    assert verify(verifier, sign(claims())) is None  # throttled, and the stale set stays unserved
    assert endpoint.fetches == 2


def test_the_outbound_key_set_client_fails_fast() -> None:
    """The `async` verifier serves nothing while a key-set fetch is outstanding, so every phase of
    it is bounded far below the 30 s a default client would wait."""
    client = build_jwks_http_client()
    phases = (
        client.timeout.connect,
        client.timeout.read,
        client.timeout.write,
        client.timeout.pool,
    )
    asyncio.run(client.aclose())

    assert all(phase is not None and phase <= 5.0 for phase in phases)


def test_the_key_set_is_not_fetched_until_a_jwt_arrives() -> None:
    _, endpoint = make_verifier()
    assert endpoint.fetches == 0  # no startup prefetch


# --- one fetch at a time, shared by its waiters (R7) ------------------------------------


class GatedJwksEndpoint:
    """A key-set endpoint that holds its answer until the test releases it, so the window under
    test — a fetch still in flight — is held open rather than raced."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.fetches = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.fetches += 1
        self.started.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        return httpx.Response(200, json=jwks_document())


def gated_verifier(endpoint: GatedJwksEndpoint) -> InboundTokenVerifier:
    """``make_verifier`` over an endpoint that answers asynchronously."""
    return InboundTokenVerifier(
        oidc=OIDC,
        allowed_subjects=(SUBJECT,),
        http=httpx.AsyncClient(transport=httpx.MockTransport(endpoint)),
        clock=Clock(),
    )


def test_a_concurrent_miss_joins_the_fetch_in_flight_and_is_admitted() -> None:
    """The throttle bounds how often a fetch starts, never whether a verify may wait for one
    already running: two calls against a cold verifier are both admitted, on the fetch they
    share."""

    async def scenario() -> tuple[list[AccessToken | None], int]:
        endpoint = GatedJwksEndpoint()
        verifier = gated_verifier(endpoint)
        token = sign(claims())

        first = asyncio.create_task(verifier.verify_token(token))
        await endpoint.started.wait()  # the first call's fetch is in flight ...
        second = asyncio.create_task(verifier.verify_token(token))
        await asyncio.sleep(0)  # ... and the second call has reached it
        endpoint.release.set()

        return await asyncio.gather(first, second), endpoint.fetches

    admitted, fetches = asyncio.run(scenario())

    assert [None if token is None else token.subject for token in admitted] == [SUBJECT, SUBJECT]
    assert fetches == 1


def test_waiters_share_a_failed_fetch_rather_than_each_retrying_it() -> None:
    """A fetch that fails is one refusal for everyone waiting on it."""

    async def scenario() -> tuple[list[AccessToken | None], int]:
        endpoint = GatedJwksEndpoint(error=httpx.ConnectError("issuer down"))
        verifier = gated_verifier(endpoint)
        token = sign(claims())

        first = asyncio.create_task(verifier.verify_token(token))
        await endpoint.started.wait()
        second = asyncio.create_task(verifier.verify_token(token))
        await asyncio.sleep(0)
        endpoint.release.set()

        return await asyncio.gather(first, second), endpoint.fetches

    refused, fetches = asyncio.run(scenario())

    assert refused == [None, None]
    assert fetches == 1


# --- the audit trail, and never the token value (R1) ------------------------------------


def test_the_accept_log_names_the_subject_and_the_client(caplog) -> None:
    verifier, _ = make_verifier()
    with caplog.at_level(logging.INFO, logger="kubecoder_mcp.token_verifier"):
        assert verify(verifier, sign(claims())) is not None
    assert SUBJECT in caplog.text
    assert "connector-client" in caplog.text


def test_no_log_line_carries_the_token_value(caplog) -> None:
    verifier, _ = make_verifier(allowed_subjects=("someone-else",), static_token="s3cret")
    admitted = sign(claims(sub="someone-else"))
    refused = sign(claims())
    with caplog.at_level(logging.DEBUG):
        verify(verifier, "s3cret")
        verify(verifier, admitted)
        verify(verifier, refused)
        verify(verifier, "garbage-bearer")

    assert caplog.text  # the paths above did log
    for token in (admitted, refused, "s3cret", "garbage-bearer"):
        assert token not in caplog.text
