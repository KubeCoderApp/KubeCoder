# KubeCoder — MCP server (north adapter)

The north-facing **MCP adapter**: a second client of the controller REST boundary (surface ①) that
exposes KubeCoder's environment, project and Claude-session operations as MCP tools to an autonomous
client. It is the Telegram bot's structural twin — same position, different caller.

Not to be confused with the *in-pod* MCP server under `worker/internal/mcp`, which faces south on
loopback inside an env pod.

## Environment

- Lives under `mcp-server/` (uv project `kubecoder-mcp`), a member of the repo's single uv workspace
  (Python 3.13); wire models come from `packages/kubecoder-contracts`. The root `CLAUDE.md` and root
  `docs/` apply.
- Work scoped to `mcp-server/`, commit to the single shared repository.

## Invariants — check these before writing code here

- **No business logic, no state, no worker.** A tool resolves arguments, makes its ① call (after a
  read where a guard or the reply needs one), shapes the reply per D265 (`docs/tool-surface.md`). If a change wants judgement or memory, it belongs behind ①.
- **Never import `kubecoder_bot`.** The two north clients are siblings; the duplication is deliberate.
- **Never re-declare a tool name, argument or schema.** Type hints on the tool signature *are* the
  schema, derived from the contracts models.
- **Every tool names its target explicitly.** An environment, session or project tool takes an
  `env`, `create_environment` excepted, which names a `repo`; a timer tool takes a `repo` or a timer
  id, never an `env` (D153). There is no "current environment".
- **Polling only** (D151). No notification, subscribe or watch tool, and nothing pushed to the
  client over MCP. An in-fleet interactive caller is nudged outside this surface, controller →
  worker → Claude's inbox (D277); the one exception that writes in is that `get_session_response`
  ignores the wait for such a caller.
- **Ride the right HTTP client.** The project run verbs use `project_controller`, the response
  long-poll uses `sessions_stream_controller`, an env call that actually waits uses
  `env_wait_controller`, everything else the default. Getting this wrong makes healthy calls die as
  spurious `503`s.

## Specs + docs

This subproject's design lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change
that alters a design or convention is not done until its doc reflects it. The consumed contract is
`../docs/api/controller-api.md` (①). The MCP tool surface is **not** one of the `docs/api/*.md`
wire contracts: it is defined by the code and documented in `docs/`.

The adapter is user-visible automation, so a change to the tool surface, its arguments or its auth
also updates `manual/docs/using/automation.md`.

## Testing

Every feature ships with tests. The MCP surface is exercised through the real MCP protocol and the
controller boundary through an `httpx.MockTransport` — never a stubbed FastMCP. Patterns and what
"covered" means: [`docs/testing.md`](docs/testing.md).

## Verification commands

```bash
uv run ruff check .        # lint — must be clean before committing
uv run ruff format --check .   # layout — `ruff format .` fixes
uv run pytest mcp-server   # this app's tests
uv run pytest              # the full workspace suite
```
