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

- **`make_context(handler, project_handler=…, stream_handler=…)`** builds an `AdapterContext` whose
  **three** controller clients ride three *distinct* mock transports. Passing a separate handler is
  how a test proves which client a tool used — the assertion is that the other recorders stayed
  **empty** ([three clients](http-timeouts.md)).
- **`mcp_session`** connects a real `ClientSession` over in-memory streams. It proves everything
  about the tool layer and nothing about HTTP. Nearly every test uses it, through the `call_tool`
  and `list_tool_names` conveniences.
- **`http_mcp_session`** runs `build_app` under an `httpx` ASGI transport with the real lifespan, so
  the actual Streamable-HTTP transport is exercised in-process with no port binding. Only
  `test_transport.py` needs it; the bearer-gate tests go one level lower still and drive raw ASGI
  scopes.
- **SSE responses** are faked as a plain `text/event-stream` body built by a small `sse(*frames)`
  helper, which always leads with a `: keepalive` comment the consumer is required to ignore.

Every test is a synchronous `def` that calls `asyncio.run(...)` — there is no asyncio plugin and no
markers. Config is the root `pyproject.toml` (`--import-mode=importlib`, which is what lets the
per-app test directories coexist without `__init__.py`).

## The modules

Tests are flat under `mcp-server/tests/`, one module per tool family plus one per non-tool concern:

- `test_env_tools.py`, `test_project_tools.py`, `test_session_tools.py` — each family driven through
  the protocol: the endpoint and method each tool hits, the body it builds, the `env` threaded into
  the ① path, the south-leg bearer, the structured result, and the refusals that become `isError`.
- `test_controller_client.py` — the ① client's request shaping and error mapping directly against
  `MockTransport`: problem+json → `ControllerError`, a non-problem body → a synthesised `internal`,
  a transport failure → the synthesised `503`, 404-on-delete → `None`.
- `test_transport.py` — the tools reachable over the real Streamable-HTTP transport, and the
  north-leg gate (401 on missing and wrong, 200 on correct, installed only when a token is set).
- `test_config.py` — `load_settings` parsing and defaults, and the startup fail-fast.

## What "covered" means

- **A new or changed tool** — a protocol test in that family's module. It must pin which ① endpoint
  the tool hits, its arguments, and its error mapping.
- **A new or changed ① call** — a contract test in `test_controller_client.py`.
- **A tool that rides a non-default client** — a test with a distinct handler per client, asserting
  the others saw nothing. This is the assertion that catches a real build dying at 15 seconds.
- **Transport or inbound-auth changes** — `test_transport.py`. **Config or startup** —
  `test_config.py`.

Some assertions exist to pin design rather than behaviour, and are meant to fail when the design
moves: the tool set is compared by **equality** so an added tool is deliberate; no tool name may
look like a push, which pins [polling-only](adapter-shape.md); the start verbs' argument schema is
pinned so the two verbs never collapse into a boolean; and the three clients' timeouts are asserted
against the constants they must clear.

Run this app's tests with `uv run pytest mcp-server`, the whole workspace with `uv run pytest`.
