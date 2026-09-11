"""The Streamable-HTTP transport surface + the north leg's one inbound gate.

Proves the env tools are reachable over the **real Streamable-HTTP transport** (in-process, no port
binding) and that ``build_app`` installs exactly one of the three gates its settings select: the
SDK's resource-server gate when OIDC is configured, the static-bearer middleware when it is not,
and nothing when neither credential is. The OIDC tests sign with a real RSA key whose public half
the stubbed key-set endpoint publishes; only the network under that fetch is stubbed. A held tool
call is pinned to answer as an event stream that pings ahead of its result (D267)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server import streamable_http
from mcp.types import InitializeResult
from sse_starlette.sse import AppStatus
from starlette.applications import Starlette

from kubecoder_mcp import server
from kubecoder_mcp.auth import BearerAuthMiddleware
from kubecoder_mcp.branding import (
    FAVICON_PATHS,
    LOGO_BYTES,
    LOGO_MEDIA_TYPE,
    ROOT_PATH,
)
from kubecoder_mcp.config import OidcSettings
from kubecoder_mcp.context import AdapterContext
from kubecoder_mcp.health import HEALTH_PATHS, READYZ_PATH
from kubecoder_mcp.server import (
    CREDENTIAL_FREE_PATHS,
    NorthGate,
    build_app,
    select_north_gate,
)

from .conftest import Handler, env_json, http_mcp_session, make_context, make_settings


@pytest.fixture(autouse=True)
def _no_leaked_uvicorn_exit(monkeypatch) -> None:
    """sse_starlette patches uvicorn's ``Server.handle_exit`` at import to set the process-global
    ``AppStatus.should_exit``, and nothing clears it: once any test in the process drives a uvicorn
    exit (the controller's ``test_main.py`` does), every event stream here ends before its
    result."""
    monkeypatch.setattr(AppStatus, "should_exit", False)


def test_env_tools_reachable_over_streamable_http() -> None:  # CT-05 over the real transport
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=env_json("e-7"))

    context = make_context(handler)

    async def _run() -> None:
        async with http_mcp_session(context) as session:
            tools = await session.list_tools()
            assert "get_environment" in {t.name for t in tools.tools}
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False
            assert result.structuredContent["envId"] == "e-7"

    asyncio.run(_run())
    assert seen["path"] == "/environments/e-7"
    assert seen["auth"] == "Bearer api-token"


# --- a held call never goes silent on the wire (D267) -----------------------------------

# The tightest idle window on a held call's path is the central nginx's 120 s proxy read timeout on
# the public route; a ping at least every 60 s lands two inside it.
PING_INTERVAL_CEILING = 60


def test_a_held_tool_call_pings_on_the_wire_ahead_of_its_result(monkeypatch) -> None:
    """Driven over the raw ASGI send stream: ``httpx.ASGITransport`` collects a whole body before it
    returns, so it could not show a ping arriving before the result. The ping interval is recorded
    as the SDK built its response, before this test shortens it to run fast — so a changed default
    in the SDK or in sse_starlette fails the ceiling, not only a missing ping."""
    built_intervals: list[float] = []

    class RecordingEventSourceResponse(streamable_http.EventSourceResponse):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built_intervals.append(self.ping_interval)
            self.ping_interval = 0.01

    monkeypatch.setattr(streamable_http, "EventSourceResponse", RecordingEventSourceResponse)

    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_environment", "arguments": {"env": "e-7", "wait": "ready"}},
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"mcp.test"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("mcp.test", 80),
    }

    async def _run() -> tuple[list[dict], list[dict]]:
        wire: list[dict] = []
        wire_when_answered: list[dict] = []
        pinged = asyncio.Event()

        async def held(_: httpx.Request) -> httpx.Response:
            await pinged.wait()
            wire_when_answered.extend(wire)
            return httpx.Response(200, json=env_json("e-7"))

        request_sent = False

        async def receive() -> dict:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": json.dumps(request).encode()}
            await asyncio.Event().wait()  # the client stays connected
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            wire.append(message)
            if message["type"] == "http.response.body" and message["body"].startswith(b":"):
                pinged.set()

        app = build_app(make_context(held))
        async with app.router.lifespan_context(app):
            try:
                async with asyncio.timeout(5):
                    await app(scope, receive, send)
            except TimeoutError:
                pytest.fail("the held call went silent: no ping reached the wire")
        return wire, wire_when_answered

    wire, wire_when_answered = asyncio.run(_run())

    [interval] = built_intervals
    assert 0 < interval <= PING_INTERVAL_CEILING
    start = wire_when_answered[0]
    assert start["type"] == "http.response.start"
    assert start["status"] == 200
    assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
    assert any(m.get("body", b"").startswith(b":") for m in wire_when_answered)
    [event] = [
        m["body"]
        for m in wire[len(wire_when_answered) :]
        if m["type"] == "http.response.body" and m["body"] and not m["body"].startswith(b":")
    ]
    [data] = [line for line in event.decode().splitlines() if line.startswith("data: ")]
    reply = json.loads(data.removeprefix("data: "))
    assert reply["id"] == 1
    assert reply["result"]["isError"] is False
    assert reply["result"]["structuredContent"]["envId"] == "e-7"


# --- the north-leg bearer gate (BearerAuthMiddleware) -----------------------------------


def _echo_app():
    async def app(scope, receive, send):  # a trivial downstream ASGI app
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def _request(app, headers: list[tuple[bytes, bytes]], path: str = "/mcp") -> int:
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    sent: dict = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]

    asyncio.run(app(scope, receive, send))
    return sent["status"]


def test_bearer_gate_rejects_missing_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    assert _request(app, headers=[]) == 401


def test_bearer_gate_rejects_wrong_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    assert _request(app, headers=[(b"authorization", b"Bearer nope")]) == 401


def test_bearer_gate_admits_correct_token() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    assert _request(app, headers=[(b"authorization", b"Bearer s3cret")]) == 200


def test_bearer_gate_rejects_non_ascii_header() -> None:
    """An internet-facing listener is sent arbitrary header bytes; a comparison on ``str`` would
    raise ``TypeError`` here (a 500) instead of refusing."""
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    assert _request(app, headers=[(b"authorization", "Bearer s3crét".encode())]) == 401


def test_bearer_gate_rejects_invalid_utf8_header() -> None:
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    assert _request(app, headers=[(b"authorization", b"Bearer \xff\xfe")]) == 401


def test_bearer_gate_admits_the_credential_free_paths_without_a_credential() -> None:
    """The logo, the root page and the two probes are uncredentialed under every gate; this
    middleware wraps the whole app, so here that has to be said out loud."""
    app = BearerAuthMiddleware(_echo_app(), token="s3cret", public=CREDENTIAL_FREE_PATHS)
    for path in CREDENTIAL_FREE_PATHS:
        assert _request(app, headers=[], path=path) == 200, path


def test_build_app_installs_gate_when_token_set() -> None:
    context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        settings=make_settings(mcp_auth_token="s3cret"),
    )
    app = build_app(context)
    assert any(m.cls is BearerAuthMiddleware for m in app.user_middleware)


def test_the_static_bearer_gate_admits_the_configured_token() -> None:
    """The in-cluster consumer's permanent path, over the real transport: the middleware
    ``build_app`` installs is wired with ``settings.mcp_auth_token``, so that credential reaches a
    tool. The neighbouring test proves the middleware is there; this one proves which token it
    holds."""
    context = make_context(
        lambda request: httpx.Response(200, json=env_json("e-7")),
        settings=make_settings(mcp_auth_token="s3cret"),
    )

    async def _run() -> None:
        async with http_mcp_session(context, headers={"Authorization": "Bearer s3cret"}) as session:
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False
            assert result.structuredContent["envId"] == "e-7"

    asyncio.run(_run())


def test_build_app_no_gate_when_token_unset() -> None:
    context = make_context(lambda request: httpx.Response(200, json=env_json()))
    app = build_app(context)
    assert not any(m.cls is BearerAuthMiddleware for m in app.user_middleware)


# --- the OAuth 2.1 resource-server gate (the OIDC shape) --------------------------------

SCOPE = "kubecoder-mcp"  # the one scope a hosted connector is told to request
# A **bare-host** issuer on purpose: ``AnyHttpUrl`` normalises it to a trailing slash, so a token
# whose `iss` is this exact string is admitted only when the raw configured string — not the
# ``AuthSettings`` URL — reaches the verifier.
OIDC = OidcSettings(
    issuer_url="https://issuer.test",
    jwks_url="https://issuer.test/keys",
    audience="https://kubecoder-mcp.test/mcp",
    public_url="https://kubecoder-mcp.test/mcp",
    scope=SCOPE,
)
SUBJECT = "operator-subject"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = "signing-key-1"


class _Jwks:
    """The issuer's key-set endpoint, built from the real public half of ``_KEY`` and recording
    every fetch it served."""

    def __init__(self) -> None:
        self.fetches = 0
        entry = json.loads(RSAAlgorithm.to_jwk(_KEY.public_key()))
        entry.update({"kid": _KID, "use": "sig", "alg": "RS256"})
        self.document = {"keys": [entry]}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.fetches += 1
        return httpx.Response(200, json=self.document)


def _jwt(scope: str | None = SCOPE) -> str:
    """A valid access token, signed by the key the stubbed key-set endpoint publishes and carrying
    the scope the gate requires; ``scope=None`` drops the claim entirely."""
    body = {
        "iss": OIDC.issuer_url,
        "aud": OIDC.audience,
        "sub": SUBJECT,
        "exp": int(time.time()) + 300,
        "client_id": "connector-client",
    }
    if scope is not None:
        body["scope"] = scope
    pem = _KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return jwt.encode(body, pem, algorithm="RS256", headers={"kid": _KID})


def _oidc_context(
    monkeypatch,
    handler: Handler | None = None,
    *,
    static_token: str | None = None,
    allowed_subjects: tuple[str, ...] = (SUBJECT,),
    oidc: OidcSettings = OIDC,
) -> tuple[AdapterContext, _Jwks]:
    """A context in the OIDC shape, with the verifier's key-set fetch on a mock transport."""
    jwks = _Jwks()
    monkeypatch.setattr(
        server,
        "build_jwks_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(jwks)),
    )
    context = make_context(
        handler or (lambda request: httpx.Response(200, json=env_json("e-7"))),
        settings=make_settings(
            oidc=oidc,
            allowed_subjects=frozenset(allowed_subjects),
            mcp_auth_token=static_token,
        ),
    )
    return context, jwks


def _http(
    app: Starlette, method: str, path: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    """One raw HTTP request against the built app (no MCP session)."""

    async def _run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp.test") as client:
            return await client.request(method, path, headers=headers or {})

    return asyncio.run(_run())


def test_select_north_gate_names_the_installed_shape() -> None:
    assert select_north_gate(make_settings(oidc=OIDC, mcp_auth_token="s3cret")) is NorthGate.OIDC
    assert select_north_gate(make_settings(oidc=OIDC)) is NorthGate.OIDC
    assert select_north_gate(make_settings(mcp_auth_token="s3cret")) is NorthGate.STATIC_BEARER
    assert select_north_gate(make_settings()) is NorthGate.NONE


def test_the_oidc_shape_installs_the_sdk_gate_and_not_the_middleware(monkeypatch) -> None:
    """One gate, never two: with a static token *and* OIDC configured the bearer middleware is not
    installed — the static credential rides the verifier instead."""
    context, _ = _oidc_context(monkeypatch, static_token="s3cret")

    app = build_app(context)

    assert not any(m.cls is BearerAuthMiddleware for m in app.user_middleware)
    assert METADATA_PATH in {route.path for route in app.routes}


def test_a_valid_jwt_reaches_a_tool_over_the_oidc_gate(monkeypatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json=env_json("e-7"))

    context, jwks = _oidc_context(monkeypatch, handler)

    async def _run() -> None:
        headers = {"Authorization": f"Bearer {_jwt()}"}
        async with http_mcp_session(context, headers=headers) as session:
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False
            assert result.structuredContent["envId"] == "e-7"

    asyncio.run(_run())
    assert seen["path"] == "/environments/e-7"
    assert jwks.fetches == 1  # the key set is fetched once and cached across the session


def test_the_static_bearer_reaches_a_tool_over_the_oidc_gate(monkeypatch) -> None:
    """The in-cluster consumer's permanent credential, ahead of any key-set work — an unreachable
    issuer or a cold cache never blocks it."""
    context, jwks = _oidc_context(monkeypatch, static_token="s3cret")

    async def _run() -> None:
        async with http_mcp_session(context, headers={"Authorization": "Bearer s3cret"}) as session:
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False

    asyncio.run(_run())
    assert jwks.fetches == 0


def test_the_oidc_gate_refuses_an_unlisted_subject(monkeypatch) -> None:
    context, _ = _oidc_context(monkeypatch, allowed_subjects=())

    response = _http(build_app(context), "POST", "/mcp", {"Authorization": f"Bearer {_jwt()}"})

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_token"


def test_the_metadata_route_answers_without_a_credential(monkeypatch) -> None:
    """RFC 9728: the metadata is public while ``/mcp`` is not."""
    context, _ = _oidc_context(monkeypatch)
    app = build_app(context)

    metadata = _http(app, "GET", METADATA_PATH)

    assert metadata.status_code == 200
    body = metadata.json()
    assert body["resource"] == OIDC.public_url
    assert body["authorization_servers"] == ["https://issuer.test/"]
    assert _http(app, "POST", "/mcp").status_code == 401


def test_the_metadata_route_always_advertises_the_scope(monkeypatch) -> None:
    """A hosted connector requests the scopes the resource advertises — and, told none, every
    scope the authorization server lists. With OIDC configured there is always a scope, so the
    metadata never comes up scopeless."""
    context, _ = _oidc_context(monkeypatch)

    body = _http(build_app(context), "GET", METADATA_PATH).json()

    assert body["scopes_supported"] == [SCOPE]


def test_the_oidc_gate_refuses_a_jwt_without_the_configured_scope(monkeypatch) -> None:
    context, _ = _oidc_context(monkeypatch)

    headers = {"Authorization": f"Bearer {_jwt(scope=None)}"}
    response = _http(build_app(context), "POST", "/mcp", headers)

    assert response.status_code == 403
    assert response.json()["error"] == "insufficient_scope"


def test_a_jwt_carrying_the_configured_scope_among_others_reaches_a_tool(monkeypatch) -> None:
    context, _ = _oidc_context(monkeypatch)

    async def _run() -> None:
        headers = {"Authorization": f"Bearer {_jwt(scope=f'openid {SCOPE}')}"}
        async with http_mcp_session(context, headers=headers) as session:
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False

    asyncio.run(_run())


def test_the_static_bearer_satisfies_the_configured_scope(monkeypatch) -> None:
    """Nobody issues the static bearer a scope; the verifier stamps the configured one on it, so
    a scope meant for connectors never locks the in-cluster consumer out."""
    context, _ = _oidc_context(monkeypatch, static_token="s3cret")

    async def _run() -> None:
        async with http_mcp_session(context, headers={"Authorization": "Bearer s3cret"}) as session:
            result = await session.call_tool("get_environment", {"env": "e-7"})
            assert result.isError is False

    asyncio.run(_run())


def test_the_two_gates_answer_a_missing_credential_differently(monkeypatch) -> None:
    """The SDK gate wraps ``/mcp`` alone and points at the metadata; the static-bearer middleware
    wraps every request and answers a bare ``Bearer`` challenge."""
    oidc_context, _ = _oidc_context(monkeypatch)
    static_context = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        settings=make_settings(mcp_auth_token="s3cret"),
    )
    static_app = build_app(static_context)

    from_sdk = _http(build_app(oidc_context), "POST", "/mcp")
    from_middleware = _http(static_app, "POST", "/mcp")

    assert from_sdk.json()["error"] == "invalid_token"
    assert "resource_metadata=" in from_sdk.headers["www-authenticate"]
    assert f"https://kubecoder-mcp.test{METADATA_PATH}" in from_sdk.headers["www-authenticate"]
    assert from_middleware.json() == {"error": "unauthorized"}
    assert from_middleware.headers["www-authenticate"] == "Bearer"
    # The middleware covers every path, so it has no unauthenticated metadata route to serve.
    assert _http(static_app, "GET", METADATA_PATH).status_code == 401


def test_the_jwks_client_is_closed_with_the_context(monkeypatch) -> None:
    context, _ = _oidc_context(monkeypatch)

    build_app(context)

    assert len(context.http_clients) == 5  # the four controller clients + the key-set client
    asyncio.run(context.aclose())
    assert all(client.is_closed for client in context.http_clients)


# --- the adapter's public face (the logo, the favicons, the root page) -------------------


def _app_per_gate(monkeypatch) -> dict[NorthGate, Starlette]:
    """One built app per gate :func:`select_north_gate` can pick."""
    oidc_context, _ = _oidc_context(monkeypatch)
    unauthenticated = make_context(lambda request: httpx.Response(200, json=env_json()))
    static = make_context(
        lambda request: httpx.Response(200, json=env_json()),
        settings=make_settings(mcp_auth_token="s3cret"),
    )
    return {
        NorthGate.OIDC: build_app(oidc_context),
        NorthGate.STATIC_BEARER: build_app(static),
        NorthGate.NONE: build_app(unauthenticated),
    }


def _handshake(context: AdapterContext) -> InitializeResult:
    """The real Streamable-HTTP handshake, returning what the server answered — the same exchange
    ``http_mcp_session`` performs, which keeps the session rather than its result."""

    async def _run() -> InitializeResult:
        app = build_app(context)
        http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://mcp.test"
        )
        try:
            async with app.router.lifespan_context(app):
                async with streamable_http_client(
                    "http://mcp.test/mcp", http_client=http_client
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        return await session.initialize()
        finally:
            await http_client.aclose()

    return asyncio.run(_run())


def test_the_handshake_carries_the_logo_as_an_inline_icon() -> None:
    """Inline rather than a link: the adapter knows its own public address only under the OIDC
    gate, and this is the one code path that serves all three."""
    context = make_context(lambda request: httpx.Response(200, json=env_json()))

    icons = _handshake(context).serverInfo.icons

    assert icons is not None
    [icon] = icons
    assert icon.mimeType == LOGO_MEDIA_TYPE
    assert icon.src.startswith(f"data:{LOGO_MEDIA_TYPE};base64,")


def test_both_favicon_paths_serve_the_logo_under_every_gate(monkeypatch) -> None:
    for gate, app in _app_per_gate(monkeypatch).items():
        for path in FAVICON_PATHS:
            response = _http(app, "GET", path)

            assert response.status_code == 200, (gate, path)
            assert response.headers["content-type"] == LOGO_MEDIA_TYPE, (gate, path)
            assert response.content == LOGO_BYTES, (gate, path)


def test_the_root_page_answers_under_every_gate_and_links_the_favicon(monkeypatch) -> None:
    for gate, app in _app_per_gate(monkeypatch).items():
        response = _http(app, "GET", ROOT_PATH)

        assert response.status_code == 200, gate
        assert '<link rel="icon" type="image/png" href="favicon.png" />' in response.text, gate
        assert "KubeCoder MCP connector" in response.text, gate


# --- the two Kubernetes probes ----------------------------------------------------------


def test_the_credential_free_paths_are_the_public_face_plus_the_two_probes() -> None:
    """Pinned by equality: a route added without deciding whether it answers uncredentialed fails
    here rather than silently joining or missing the set the bearer middleware skips."""
    assert CREDENTIAL_FREE_PATHS == {"/", "/favicon.png", "/favicon.ico", "/healthz", "/readyz"}


def test_both_probes_answer_a_bare_success_under_every_gate(monkeypatch) -> None:
    """Against every gate rather than the two that exempt them by construction: under the static
    bearer the middleware wraps every request, so an uncredentialed probe answers 200 only because
    the install site handed it the set above."""
    for gate, app in _app_per_gate(monkeypatch).items():
        for path in HEALTH_PATHS:
            response = _http(app, "GET", path)

            assert response.status_code == 200, (gate, path)
            assert response.json() == {"status": "ok"}, (gate, path)


def test_readiness_answers_from_the_adapter_alone() -> None:
    """Nothing behind ``/readyz`` reaches the controller — it rolls under ``Recreate`` (D141), so a
    readiness that depended on it would pull the adapter out of its Service on every deploy."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=env_json())

    context = make_context(handler)

    assert _http(build_app(context), "GET", READYZ_PATH).status_code == 200
    assert seen == []
