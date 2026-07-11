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
- The project run-verbs ride a **dedicated** long-read `httpx` client wrapped as
  `AdapterContext.project_controller` (`PROJECT_COMMAND_TIMEOUT` — the buffered
  `build`/`test`/`lint`/`setup` calls outlive the 15 s default; the fast `list_projects` GET stays on
  the default `controller`). The headless `get_session_response` long-poll rides a **third**
  dedicated *streaming* client wrapped as `AdapterContext.sessions_stream_controller`
  (`RESPONSE_STREAM_TIMEOUT` — a mirror of the controller's `STREAM_TIMEOUT`, `read = 60 s > the
  worker's 20 s SSE heartbeat`, no total ceiling; the buffered clients would kill a quiet-but-alive
  turn between heartbeats). All three extra clients live on `AdapterContext.http_clients` alongside
  the default; `aclose()` tears down every registered client.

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
  `kubecoder_bot`, and it grows the project (`list_projects` / `run_project_command`, Task 05) + the
  session lifecycle + headless-drive methods (Task 06 — `list_sessions` / `start_session` /
  `create_headless_session` / `get_session_status` / `end_session` / `send_session_message` /
  `get_session_log` / `interrupt_session` and the streaming `stream_session_response`) the bot never
  gets. `stream_session_response` is the one `client.stream(...)` + `aiter_lines()` SSE consumer — it
  parses the worker's `event: log`* → terminal `event: result` (or bounded `event: incomplete`) frames
  down to one `ResultEvent | None`, and MUST ride the dedicated streaming client.

## Tool families + the registration structure (`server.py` + `tools/`)

- Every tool family registers onto **one** `FastMCP` via a `register_*_tools(mcp, context)` function.
  `build_server(context)` creates the server and calls each family's register function; Task 04 wires
  `register_env_tools`, Task 05 adds `register_project_tools`, and Task 06 adds
  `register_session_tools` **there** — no transport rework, just another registration call.
- Tools live in `tools/`, one module per family (`tools/environment.py`, `tools/project.py`,
  `tools/session.py`). A tool is an `async def` decorated with `@mcp.tool()`; its **signature type
  hints become the input schema** and its return annotation the output schema — both derived from the
  `kubecoder_contracts` pydantic models (CT-21), never re-declared. Each session/project tool (and
  every env tool) carries an **explicit `env`** identifier — there is no implicit "current env"
  (CT-20). Two deliberate output shapings, both presentation not re-declared models: `list_projects`
  returns `{project, description, cwd}` rows (dropping the `ProjectView` `repo` disambiguator except
  on same-named collisions); the **session** tools return the adapter's own small shapes
  (`{session_id}`, `{session_id, cwd, status, mode}`, `{turn, state, text}`, `{text}`) because the
  operator's uniform `{status, mode}` and `session_id` handle are *bridged* from the 075 ① shapes
  rather than passed through — see [the session-family notes](#the-session-family-tools-session-py).
- **The session family (`tools/session.py`).** Layered exactly as the slice specifies: shared
  lifecycle (`start_session` / `start_headless_session` — two verbs, **not** an `interactive`
  boolean — `list_sessions` / `get_session` / `end_session`) + headless-only drive
  (`send_session_message` / `get_session_response` / `get_session_log` / `interrupt_session`). Three
  bridges the writer must not get wrong:
  - **Identity (M1).** The MCP `session_id` **is** the ① session `name` (the stable `claude`,
    `claude-2` key), never a Claude UUID. `start_session` returns `SessionOpResult.name` (not its
    interactive-UUID `session_id`); `start_headless_session` returns the create `StatusSnapshot.name`
    (its `session_id` is empty until the first turn); every incoming `session_id` is sent as the ①
    `{name}` path param.
  - **Status/mode bridge (M1).** `mode` is straight from `SessionView.mode` / `StatusSnapshot.mode`.
    `status` on `list_sessions` is the **coarse** `SessionView.state` (`running`/`stopped`). `status`
    on `get_session` is the fine `HeadlessStatus` for a headless session and — because
    `StatusSnapshot.status` is `None` for an interactive one — the coarse `running` for an interactive
    session (never the raw `None`). `project` is **omitted** from the session outputs (the 075 ①
    shapes carry no launch-project field; reconstructing it from `cwd` is lossy).
  - **Start-cwd resolution (M2).** The ① start bodies accept only `cwd`, so the tools collapse
    `project?`/`cwd?` to one `cwd`: neither ⇒ no ① `cwd` (worker's env root); `cwd` only ⇒ verbatim;
    `project` only ⇒ resolved against `list_projects` (exactly one match ⇒ its cwd; none ⇒ error;
    many — a name shared across the env's repos, notably `root` under a multi-repo env ⇒ a
    disambiguation error asking for `cwd`); both ⇒ an ambiguity error.
  - **Headless-only guard (CT-17).** The four drive tools first look the kind up via a status
    snapshot and reject an interactive session with a clean tool error, never forwarding a doomed
    call. `get_session_response` is the **sole** delivery path (polling only, CT-18); it long-polls
    with a large default `wait_ms` and maps the SSE result to `state ∈ running | done | error |
    interrupted` (`running` = the wait expired with no terminal result).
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
