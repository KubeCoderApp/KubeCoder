# Conventions

The adapter's structural conventions, grounded in the code under `mcp-server/src/kubecoder_mcp/`.
The governing principle: the adapter is a **pure north-facing adapter** (the bot's twin, D043/D151)
— it holds no env state, maps MCP tool calls onto controller ① endpoints, and returns the shared
`kubecoder_contracts` wire models. It calls surface ① outbound and exposes an MCP Streamable-HTTP
surface inbound; it **never** talks to the worker (CT-19).

## Runtime wiring (`context.py` + `main.py`)

- `AdapterContext` (`context.py`) is the wired-together runtime: `settings` + the `ControllerClient`
  (surface ①) + the list of owned `httpx` clients. `build_context(settings)` constructs it;
  `main.py` loads settings, **fails fast if `KUBECODER_API_TOKEN` is missing** (the adapter is
  useless without the operator bearer), builds the context, builds the ASGI app, and serves it on the
  configured bind host/port.
- Deliberately thin: unlike the bot there is no inbound event sink and no in-memory UI state — the
  surface is stateless request/response, **polling only** (no server→client notifications, CT-18).
- Tasks 05/06 stash their **dedicated** long-timeout `httpx` clients on `AdapterContext.http_clients`
  (the project run-verbs need a long buffered read; the response long-poll needs a long streaming
  read) — separate from the default 15 s client the env tools ride. `aclose()` already tears down
  every registered client.

## The controller client (`controller_client.py`)

- `ControllerClient` wraps one shared `httpx.AsyncClient` (15 s timeout,
  `CONTROLLER_TIMEOUT_SECONDS`), prefixes `base_url`, and sends `Authorization: Bearer <api_token>`.
  Every method returns the shared **wire-contract models verbatim** (`Environment`, `SyncResult`, …)
  — the adapter does no remodelling (CT-21).
- Non-2xx → `ControllerError(status, Problem)` (problem+json parsed; non-problem bodies synthesised).
  A **transport failure** (`httpx.RequestError`) never produced a status, so `_request` wraps it into
  a `ControllerError` carrying a synthesised `503 controller-unreachable` `Problem` (the bot idiom).
  `delete_environment` treats 404 as success → returns `None`. This is the **only** place
  HTTP-to-controller logic lives.
- It is a **separate** client from the bot's (same shape, different file): the adapter must not import
  `kubecoder_bot`, and it grows the project + session/drive methods the bot never gets (Tasks 05/06).

## Tool families + the registration structure (`server.py` + `tools/`)

- Every tool family registers onto **one** `FastMCP` via a `register_*_tools(mcp, context)` function.
  `build_server(context)` creates the server and calls each family's register function; Task 04 wires
  `register_env_tools`, and Tasks 05/06 add `register_project_tools` / `register_session_tools`
  **there** — no transport rework, just another registration call.
- Tools live in `tools/`, one module per family (`tools/environment.py`). A tool is an `async def`
  decorated with `@mcp.tool()`; its **signature type hints become the input schema** and its return
  annotation the output schema — both derived from the `kubecoder_contracts` pydantic models (CT-21),
  never re-declared. Each session/project tool (and every env tool) carries an **explicit `env`**
  identifier — there is no implicit "current env" (CT-20).
- **Error mapping (`tools/errors.py`).** Every tool body wraps its single ① call in
  `call_controller(...)`, which converts a `ControllerError` (a problem+json refusal or the
  synthesised transport `503`) into an MCP **tool error** (`ToolError` → `isError` result) the calling
  LLM sees as the tool's own rejection — mirroring the in-pod worker server's `toolError` shape. A
  *successful* command that merely reports failure (a project build with `ok=false`, Task 05) is **not**
  an error — it is a normal tool result.

## Transport (`server.py`) + the north-auth gate (`auth.py`)

- The transport is the Python `mcp` SDK's **Streamable-HTTP** server (`FastMCP.streamable_http_app()`,
  served by uvicorn) — the north-facing mirror of the worker's Go Streamable-HTTP transport.
- **Transport shape** (deliberate): `stateless_http` + `json_response` — the surface is
  request/response and polling-only, so a buffered JSON reply per tool call suffices and a stateless
  server needs no session affinity behind the Deployment's Service. DNS-rebinding protection is
  **off** — that guard defends browser-facing localhost servers; this adapter's client is another
  in-cluster pod, and the north-leg boundary is a bearer token / NetworkPolicy, not a Host check.
- **North-auth gate** (`auth.py`, the flagged boundary — see [authorization.md](authorization.md)):
  when `KUBECODER_MCP_AUTH_TOKEN` is set, `BearerAuthMiddleware` requires `Authorization: Bearer
  <token>` on every inbound request (401 otherwise); when unset the gate is not installed (the
  operator relies on a NetworkPolicy). This is only the **config knob** — the full scheme is an
  operator deploy decision.

## Config (`config.py`)

All config is read from the pod environment in `load_settings` — the adapter holds **no** business
config. Keys + defaults are the env-var contract in [authorization.md](authorization.md). Secrets are
ESO-materialised env vars — **never** in code or config files.

## Code style

Ruff is configured once at the workspace root and applies here (`py313`, line 100,
`E/W/F/I/B/C4/UP`); `kubecoder_mcp` is first-party for isort. Every module starts with
`from __future__ import annotations`. Run `uv run ruff check .` before committing.
