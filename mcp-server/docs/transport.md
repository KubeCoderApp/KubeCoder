# The Streamable-HTTP surface

The adapter serves the Python `mcp` SDK's **Streamable-HTTP** transport —
`FastMCP.streamable_http_app()` under uvicorn — at the path **`/mcp`** on the configured bind
host and port. It is the north-facing mirror of the worker's Go Streamable-HTTP transport.

Beside it the adapter serves six small routes and nothing else — no REST API and no metrics
endpoint. Three are its [public face](#the-public-face): `/`, `/favicon.png` and `/favicon.ico`. Two
are the Kubernetes probes [`/healthz` and `/readyz`](#the-two-probes). All five are served whichever
gate below is installed and answer without a credential under every one of them. The sixth is the
protected-resource metadata, which exists only under the resource-server gate.

## Two switches, both deliberate

`build_server` sets `stateless_http=True` and `json_response=True`. Together they mean each tool
call is a self-contained request answered by a buffered JSON body — no SSE back to the client, no
server-side session, nothing to resume.

This is possible only because the surface is [polling-only](adapter-shape.md): with no
server→client notifications there is nothing a persistent stream would carry. And it is worth
having because a stateless server needs **no session affinity** behind the Deployment's Service —
any replica can answer any request, so the Service can load-balance freely and a restarted pod
loses nothing.

DNS-rebinding protection is turned **off** (`TransportSecuritySettings`). That guard exists to
protect an MCP server bound to localhost on a developer's machine from a browser that has been
tricked into calling it. Nothing reaches this adapter that way — a client dials it by its in-cluster
Service name, or by the public hostname a stage puts in front of it — and a `Host`-header check would
reject legitimate in-cluster names. The boundary is the gate below.

## The inbound gate — one of three, never two stacked

`select_north_gate(settings)` names the gate; `build_app` installs that one and no other. Startup
logs the same value, so the log cannot drift from the shape actually serving.

| Settings | Gate |
| --- | --- |
| the five OIDC values set | the SDK's resource-server gate, deciding through `InboundTokenVerifier` |
| those unset, `KUBECODER_MCP_AUTH_TOKEN` set | `BearerAuthMiddleware` |
| neither | none |

Which credentials each gate admits is [authorization](authorization.md); the
[configuration](configuration.md) names the variables. The mechanics are here.

### The resource-server gate

`FastMCP` is handed `AuthSettings` plus the verifier, and wires the SDK's own pieces: an
`AuthenticationMiddleware` over a `BearerAuthBackend` resolves every presented bearer through the
verifier, and a `RequireAuthMiddleware` guards the **`/mcp` route alone**.

- The protected-resource metadata (RFC 9728) is a route of its own and answers **unauthenticated** —
  which is what lets a client discover where to get a token. The SDK inserts
  `/.well-known/oauth-protected-resource` ahead of `KUBECODER_MCP_PUBLIC_URL`'s path, so a public URL
  ending in `/mcp` publishes it at `/.well-known/oauth-protected-resource/mcp`. The body names that
  public URL as the `resource` and the issuer as the one authorization server — as `AuthSettings`'
  URL type normalises it, so a bare-host issuer is advertised with a trailing slash it does not carry
  in a token's `iss`. `scopes_supported` is always present and is the one scope
  `KUBECODER_MCP_OIDC_SCOPE` names — the scope is part of the set that turns this gate on
  ([configuration](configuration.md)).
- A refused request is **401** with `{"error":"invalid_token"}` and a `WWW-Authenticate` whose
  `resource_metadata=` points at that metadata URL. A JWT the verifier admits but which lacks the
  configured scope is **403** `insufficient_scope`, the SDK's own answer.
- A configured static bearer is admitted by the verifier's short-circuit, not by a second
  middleware — a request meets exactly one decision either way.

### The static-bearer middleware

- It is **ASGI middleware**, wrapping the whole app. It runs before any MCP framing, so an
  unauthorized request is rejected without a protocol handshake.
- It gates **every HTTP request** but the [credential-free paths](#the-two-probes), which
  `build_app` hands it at the install site as a required constructor argument — so no construction of
  it can forget to name its exemptions, and the middleware itself holds no opinion about which paths
  those are.
- A missing or malformed header, or a wrong token, gets **401** with
  `WWW-Authenticate: Bearer` and a small JSON body.
- Non-HTTP scopes (lifespan) pass straight through.

Whichever gate holds the request, the static token is compared in one place — `auth.token_matches`,
`hmac.compare_digest` over **utf-8 bytes**, so it leaks nothing through timing and an `Authorization`
header carrying non-ASCII or invalid UTF-8 is a 401 rather than a 500.

## The public face

`branding.py` carries the KubeCoder logo onto the four surfaces a hosted connector looks in, and its
`PUBLIC_PATHS` is the single definition of the three HTTP paths among them:

- **`GET /favicon.png` and `GET /favicon.ico`** — the same PNG bytes under both paths, both served
  as `image/png`: the media type describes the bytes, not the path.
- **`GET /`** — a minimal HTML page whose visible text is exactly `KubeCoder MCP connector`,
  carrying `<link rel="icon" type="image/png" href="favicon.png" />`.
- **The MCP handshake's `serverInfo` icon** — the same image carried **inline**, as a
  `data:image/png;base64,` URI rather than a link, because the adapter knows its own public address
  only under the resource-server gate (`KUBECODER_MCP_PUBLIC_URL`) and one code path serves all
  three gates.

`build_server` registers the three routes through `FastMCP.custom_route`, which appends them beside
the auth-wrapped `/mcp` route rather than under it. **All three answer without a credential under
every gate** (D256): under the resource-server gate because `RequireAuthMiddleware` guards `/mcp` alone,
under the static-bearer gate because the middleware is handed a set that names them
([below](#the-two-probes)), and where no gate is installed there is nothing to skip. That is the
point of them — a hosted connector fetches a favicon, and an operator opens the bare hostname, before
either holds a token.

Each answers from a module constant — the page is a literal and the logo bytes are read once at
import — so no route among them reaches the controller or the MCP machinery. Where the bytes come
from, and how they survive being packaged, is [deployment](deployment.md).

## The two probes

`GET /healthz` and `GET /readyz` each answer `200 {"status": "ok"}` — the two paths
[every service here exposes](../../docs/api/README.md), so the kubelet's probes, a monitor or an
uptime check aimed at either get an answer here as they do from the controller and the bot.
`health.py` registers both through the same `FastMCP.custom_route` the public face uses, so they too
sit beside the auth-wrapped `/mcp` rather than under it.

**One handler serves both paths**, because neither has a dependency to check. Readiness reaches the
controller for nothing: the controller rolls under `Recreate` (D141), so a readiness that depended on
it would pull the adapter out of its Service on every controller deploy, taking fleet reach from
every granted environment for the length of the roll. What is left to prove is that uvicorn is bound
and serving this app — which is exactly what liveness proves.

`server.CREDENTIAL_FREE_PATHS` is the public face plus these two: **every path the adapter answers
without a credential under any gate**, and what `build_app` hands the static-bearer middleware. That
gate is the only one that needs telling, since it wraps every request; the other two exempt these
routes by construction. `branding.PUBLIC_PATHS` stays the public face's own three rather than
growing, so "the public face" and "answers without a credential" meet at one composition site instead
of one name absorbing the other.
