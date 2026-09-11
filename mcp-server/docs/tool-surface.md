# Declaring a tool

Twenty-five tools in three families, all registered onto one `FastMCP`. A family is a module under
`tools/` exporting `register_<family>_tools(mcp, context)`; `build_server` creates the server and
calls each in turn. Adding a family is one module and one line — no transport work.

| Family | Module | Tools |
| --- | --- | --- |
| Environment | `tools/environment.py` | list / get / create / delete / stop / kill / start / reset / rename / restart / cleanup-repo |
| Project | `tools/project.py` | `list_projects` + the `build` / `test` / `lint` / `setup` verbs |
| Session | `tools/session.py` | the lifecycle and headless-drive tools — see [session tools](session-tools.md) |

The full set is pinned by an **equality** assertion, not a subset check
(`tests/test_session_tools.py`'s `test_registers_the_full_tool_surface`), so adding or renaming a tool is a deliberate act that fails
the suite until the expectation moves with it.

## Nothing about a tool is declared twice

A tool is an `async def` decorated with `@mcp.tool()`. Its **signature** becomes the input schema and
its **return annotation** becomes the output schema, both derived by FastMCP from the pydantic types
— which are the `kubecoder_contracts` wire models. There is no second copy of a name, an argument
list or a schema anywhere in the adapter, and none in the client either: the client reads them off
the live `tools/list`.

This is the same principle the worker's in-pod tools follow, reached by a different mechanism. The
worker's Claude is served from a generated `tooldefs.json` artifact because a Go binary cannot
introspect pydantic at runtime; the adapter is itself Python, so it derives its schemas in-process
and consumes no artifact. See
[the contracts module map](../../packages/kubecoder-contracts/docs/module-map.md) for the artifact
side.

Two things carry the human-readable half:

- **The docstring is the tool description** the calling model reads — it is interface, not
  commentary. It should say what the tool does, what it returns, and what makes it fail.
- **`Annotated[T, Field(description=...)]` describes an argument.** Descriptions shared across tools
  are module-level aliases rather than repeated literals: `Env`, `Project`, and the session family's
  `SessionId` / `ExpectConversationId` / the `Start*` launch arguments, and the env family's
  `Wait` / `WaitMs` / `IncludeSetupOutput`. `tools/project.py` and `tools/session.py` import `Env`
  from `tools/environment.py`, so the env identifier is described once for all 24 tools that take
  it.

The server itself also carries `instructions` (`server.py`'s `SERVER_INSTRUCTIONS`) — the orientation the client sees
before any tool: what the server is for, and that every tool names its environment explicitly.

## Every tool names its environment (D153)

There is no server-side "current environment" and no way to set one. Every tool that acts on an
environment takes an explicit `env` argument; `list_environments`, which targets no single
environment, is the only exception.

The reason is the client. An autonomous agent fans out across several environments concurrently
over one stateless connection — with an implicit current env, two interleaved calls would race for
it, and a stateless transport could not hold it anyway. Explicit `env` also makes every tool call
self-contained in the transcript, so a call can be read, retried or replayed on its own.

## Where output is shaped, and where it is not

Return the contracts model whenever it fits, and return it whole: the env tools return
`Environment`, `list_environments` the `EnvironmentListResponse` envelope — `items` beside
`unprojectable`, the ids whose record the controller holds but could not read on that call (D248) — and the
project verbs return `ProjectCommandResult`, unshaped. A model annotation is also what makes the
structured result an object of its own: FastMCP wraps a bare `list` return under a `result` key, so
unwrapping an envelope to its items would cost the caller the field names *and* the second class.
Three places deviate, all **presentation** — none of them re-declares a wire model:

- **`list_projects`** returns `{project, description, cwd}` rows and drops `ProjectView.repo`, which
  is noise in the common case. The `repo` key is added back **only** to rows whose `project` name
  collides across the env's repos — a `root` per cloned repo, typically — so the disambiguator
  appears exactly where it disambiguates (`tools/project.py`'s `_project_rows`).
- **The session tools** return the adapter's own small models, because the handle and status they
  present are bridged rather than passed through ([session tools](session-tools.md)).
- **`list_environments` and `get_environment`** return the same `Environment` with every setup
  step's `outputTail` **blanked** — a `model_copy`, so the declared reply shape is still exactly
  ①'s. Step names and statuses are untouched, since they are the failed-step signal; only the
  captured output goes, because a many-step env carries up to 4 KB per step and a long fleet pass
  paid for all of it on every call. `list_environments` never carries a tail at all;
  `get_environment` carries one only under `include_setup_output`. **The other nine env tools do not
  deviate** — a lifecycle verb returns ①'s `Environment` unshaped, tails included, because the
  reader is where the cost repeats. Blanking rather than dropping is forced by the field being a
  non-optional `str` — which is why both docstrings say a blank tail means *suppressed*, not a step
  that printed nothing (`tools/environment.py`).

Tools whose ① call returns no content return `{}` rather than null, so the client always gets an
object.
