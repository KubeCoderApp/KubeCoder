# Testing

Two boundaries, and both are faithful. Nothing we control is faked: the real
`ControllerClient` runs and the real MCP server answers — only the network under them is stubbed
([real-implementation-testing.md](../../docs/conventions/real-implementation-testing.md)).

- **The controller (①)** is stubbed at the HTTP boundary with an `httpx.MockTransport`. A recording
  handler closure captures the method, URL, bearer and body of every request a tool produced, so an
  assertion can be made about what the controller *saw*.
- **The MCP surface** is driven through the **real MCP protocol** — never a stubbed FastMCP. Tool
  dispatch, schema derivation, structured content and `isError` conversion all really run.

## The harnesses

`tests/conftest.py` is a helper module, imported relatively (`from .conftest import ...`); it holds
no pytest fixtures. Read it first.

- **`make_context(handler, project_handler=…, stream_handler=…, env_wait_handler=…)`** builds an
  `AdapterContext` whose **four** controller clients ride four *distinct* mock transports. Passing a
  separate handler is how a test proves which client a tool used — the assertion is that the other
  recorders stayed **empty** ([four clients](http-timeouts.md)).
- **`mcp_session`** connects a real `ClientSession` over in-memory streams. It proves everything
  about the tool layer and nothing about HTTP. Nearly every test uses it, through the `call_tool`
  and `list_tool_names` conveniences.
- **`http_mcp_session`** runs `build_app` under an `httpx` ASGI transport with the real lifespan, so
  the actual Streamable-HTTP transport is exercised in-process with no port binding. Only
  `test_transport.py` needs it; the gate tests go lower still — the static-bearer ones drive raw
  ASGI scopes, the resource-server ones one raw HTTP request against the built app. The handshake
  test builds its own client rather than using it, because it needs the `InitializeResult` this
  harness consumes and discards. The held-call test goes lower too: the `httpx` ASGI transport
  collects a whole body before it returns, so it cannot show a ping landing ahead of a result, and
  the test drives the app's raw ASGI send stream under its lifespan instead.
- **SSE responses** are faked as a plain `text/event-stream` body built by a small `sse(*frames)`
  helper, which always leads with a `: keepalive` comment the consumer is required to ignore.

Every test is a synchronous `def` that calls `asyncio.run(...)` — there is no asyncio plugin and no
markers. Config is the root `pyproject.toml` (`--import-mode=importlib`, which is what lets the
per-app test directories coexist without `__init__.py`).

One piece of process-global state needs resetting. At import, sse_starlette patches uvicorn's
`Server.handle_exit` to set `AppStatus.should_exit`, and nothing clears it — so once any test in the
process drives a uvicorn exit (the controller's `test_main.py` does), every event stream answered
afterwards ends before its result. `test_transport.py` resets the flag in an autouse fixture, and
`test_main.py` sets it and the automatic-drain switch through `monkeypatch`, so neither leaks.

## The modules

Tests are flat under `mcp-server/tests/`, one module per tool family plus one per non-tool concern:

- `test_env_tools.py`, `test_project_tools.py`, `test_session_tools.py`, `test_timer_tools.py`,
  `test_file_tools.py` — each family driven through
  the protocol: the endpoint and method each tool hits, the body it builds, the `env` threaded into
  the ① path, the south-leg bearer, the structured result, and the refusals that become `isError`.
- `test_controller_client.py` — the ① client's request shaping and error mapping directly against
  `MockTransport`: problem+json → `ControllerError`, a non-problem body → a synthesised `internal`,
  a transport failure → the synthesised `503`, 404-on-delete → `None`.
- `test_transport.py` — the tools reachable over the real Streamable-HTTP transport, a held tool
  call pinging on the wire ahead of its result (D267), the north gate, and the public face: which of
  the three shapes a given `Settings` selects, a valid JWT and
  the static bearer each reaching a tool through the resource-server gate, an unlisted subject and a
  missing credential refused, the metadata route answered without a credential, the two gates'
  differing refusals, the handshake's inline icon, and the root page, both favicons and both probes
  answered without a credential under each of the three gates — with the credential-free set itself
  pinned by equality, so a route added without deciding whether it takes one fails here rather than
  silently joining or missing it.
- `test_token_verifier.py` — the north leg's whole authorization decision in isolation, against
  JWTs signed with a real key whose public half a stubbed key-set endpoint publishes: the claim
  rules and the mapping onto an `AccessToken`, every refusal (algorithm, `kid`, signature, issuer,
  audience, expiry, subject), the static bearer's short-circuit, the key-set cache and its refetch
  throttle, concurrent misses joining the one fetch in flight and sharing its outcome — admitted or
  refused — against a key-set endpoint that holds its answer until the test releases it rather than
  a raced one, and the log lines, which name the subject and never the token.
- `test_config.py` — `load_settings` parsing and defaults, and the three startup refusals: a
  missing client token; an OIDC set that is partial or blank — including a set missing only the
  scope, and a scope named without the other four; and a scope carrying more than one token, pinned
  across the whitespace that can separate them (space, tab, newline) beside the padded single token
  that still starts.
- `test_main.py` — the entrypoint and its shutdown: `main` run whole against a recording
  `uvicorn.Server.run`, pinning the drain bound inside Kubernetes' 30s grace and the call cut inside
  that bound; and a real uvicorn server on a socket, stopped through its SIGTERM handler on its own
  thread (where uvicorn installs no signal handlers), where a held call that returns inside the
  drain completes and one that never returns answers the shutdown tool error.
- `test_branding.py` — where the logo comes from at runtime: that it is read through the installed
  package rather than a path relative to the repo root, that those bytes are the repo's one
  committed copy, that the handshake icon decodes back to them, and that the public path set is the
  three a connector probes.

## What "covered" means

- **A new or changed tool** — a protocol test in that family's module. It must pin which ① endpoint
  the tool hits, its arguments, and its error mapping.
- **A new or changed ① call** — a contract test in `test_controller_client.py`.
- **A tool that rides a non-default client** — a test with a distinct handler per client, asserting
  the others saw nothing. This is the assertion that catches a real build dying at 15 seconds.
- **Transport or gate-wiring changes** — `test_transport.py`; **a change to what a credential must
  carry to be admitted, or to how the key set behind that decision is fetched** —
  `test_token_verifier.py`. **Config or startup** — `test_config.py`; **the serving call or its
  shutdown** — `test_main.py`; **the packaged logo or the set of public paths** — `test_branding.py`.

Some assertions exist to pin design rather than behaviour, and are meant to fail when the design
moves: the tool set is compared by **equality** so an added tool is deliberate; no tool name may
look like a push, which pins [polling-only](adapter-shape.md); the ping interval a held call's event
stream is built with is asserted at 60 seconds or under before the test shortens it to run fast, so
an upgrade that moves sse_starlette's default fails even while pings still arrive; the start verbs'
argument schemas are pinned by equality, so the two verbs never collapse into a boolean, the first-turn seed stays
interactive-only while `resume`, the four launch knobs and the four sandbox and fleet opt-out knobs
stay headless-only, and the four create
knobs the fleet surface deliberately withholds are asserted *disjoint* from that schema; the
conversation guard is asserted present and optional on every handle-taking tool and absent from both
start verbs; the four clients' timeouts are asserted against the constants they must clear; and the resource-server wiring is pinned where
it is easy to
get subtly wrong — the verifier receives the issuer string as configured rather than a URL type's
normalisation of it, the configured scope is both advertised and required and the static bearer
satisfies it, the key-set client is registered for teardown, and the middleware is not stacked on
top of the SDK's gate. The credential-free paths are pinned the same way, against **every** gate
rather than against the one that exempts them, off a helper that builds one app per gate. `/readyz`
is pinned a second way, against a recording controller transport that stays empty — readiness that
reached the controller would be a design change, not a refactor.

Run this app's tests with `uv run pytest mcp-server`, the whole workspace with `uv run pytest`.
