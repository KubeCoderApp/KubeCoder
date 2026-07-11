# Testing

Grounded in `mcp-server/tests/`. Two boundaries, two harnesses — both faithful, no new fakes of
controlled components (root `docs/conventions/real-implementation-testing.md`).

## Where tests live

Flat under `mcp-server/tests/`:

- `conftest.py` — shared helpers: `make_settings`, `make_context`/`make_client` (a real
  `ControllerClient` over an `httpx.MockTransport`), `env_json`, and the two MCP harnesses
  (`mcp_session`, `http_mcp_session`) + the `call_tool` / `list_tool_names` / `tool_error_text`
  conveniences. Read this first.
- `test_controller_client.py` — the surface-① client's request shaping + error mapping, contract-
  tested against `httpx.MockTransport` (method / URL / bearer / body; problem+json → `ControllerError`;
  transport failure → synthesised `503`; 404-on-delete → `None`).
- `test_env_tools.py` — the environment tools driven through the **real MCP protocol**: each tool hits
  the right ① endpoint with the right method/body, the explicit `env` is threaded into the ① path, the
  operator bearer is sent, and a problem+json refusal surfaces as an MCP tool error (`isError`).
- `test_transport.py` — the tools reachable over the **real Streamable-HTTP transport** (in-process,
  no port binding) + the north-leg `BearerAuthMiddleware` gate (401 missing/wrong, 200 correct; and
  `build_app` installs the gate iff a token is set).
- `test_config.py` — `load_settings` env parsing/defaults + the startup fail-fast on a missing bearer.

`pytest` runs from the workspace root with `--import-mode=importlib`; shared helpers are imported
relatively (`from .conftest import …`). Run this app's tests with `uv run pytest mcp-server`; the full
suite with `uv run pytest`.

## The two boundaries

- **The controller (surface ①)** is faked at the HTTP boundary with an `httpx.MockTransport` — the
  adapter's real `ControllerClient` runs, only the network is stubbed. A recording `handler` closure
  captures the method/URL/bearer/body each tool call produced. This is the same treatment the bot uses
  for its controller-client contract tests.
- **The MCP surface** is exercised through the **real MCP protocol** — never a stubbed FastMCP.
  `mcp_session` connects a real `ClientSession` over in-memory streams; `http_mcp_session` drives the
  real Streamable-HTTP transport in-process via an `httpx` ASGI transport. Both run the full server
  (tool dispatch, structured content, `isError` conversion). Assert on the `CallToolResult`
  (`isError`, `structuredContent`, the tool-error text) and on what the controller saw.

## What "covered" means

- A new/changed controller call → a `test_controller_client.py` contract test against `MockTransport`.
- A new/changed tool (name, arg schema, which ① endpoint it hits, its error mapping) → a
  `test_env_tools.py` protocol test.
- Transport / inbound-auth changes → `test_transport.py`.
- Config/startup changes → `test_config.py`.

A feature without a test is incomplete (CLAUDE.md). When Tasks 05/06 add the project + session tool
families, extend `test_env_tools.py`'s pattern (a new `test_*_tools.py` per family) and add their ①
client methods to `test_controller_client.py`.
