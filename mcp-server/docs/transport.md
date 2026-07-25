# The Streamable-HTTP surface

The adapter serves the Python `mcp` SDK's **Streamable-HTTP** transport —
`FastMCP.streamable_http_app()` under uvicorn — at the path **`/mcp`** on the configured bind
host and port. That is the whole surface: there is no REST API, no metrics endpoint and no health
path. It is the north-facing mirror of the worker's Go Streamable-HTTP transport.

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
tricked into calling it. This adapter's client is another pod in the cluster, not a browser, and its
boundary is a bearer token — a `Host`-header check would add nothing and would reject legitimate
in-cluster names.

## The inbound gate

`build_app` installs `BearerAuthMiddleware` **if and only if** `KUBECODER_MCP_AUTH_TOKEN` is
configured (`server.py:61-63`, asserted in `tests/test_transport.py:83-95`). The token itself and the
trust model are [authorization](authorization.md); the mechanics are:

- It is **ASGI middleware**, wrapping the whole app. It runs before any MCP framing, so an
  unauthorized request is rejected without a protocol handshake.
- It gates **every HTTP request**, not just `/mcp`. There is no exempt path — which is why the
  pod's probes cannot be HTTP ([deployment](deployment.md)).
- A missing or malformed header, or a wrong token, gets **401** with
  `WWW-Authenticate: Bearer` and a small JSON body.
- The comparison is `hmac.compare_digest`, so it does not leak the token through timing.
- Non-HTTP scopes (lifespan) pass straight through.
