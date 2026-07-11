# KubeCoder — MCP server (north adapter)

This is the north-facing **MCP-server adapter** of KubeCoder — the bot's structural twin (D151): a
**second client of the controller REST boundary** (surface ①, D043) that exposes KubeCoder's
environment, project, and Claude-session operations to an **autonomous MCP client** (the out-of-scope
Ansible patch-scheduler's Claude session). It holds no business logic — it maps MCP tool calls onto
controller ① endpoints and returns the shared `kubecoder_contracts` wire models. It reaches
environments (and, per Tasks 05/06, projects + sessions) **only** via surface ①; it never talks to
the worker directly.

Do **not** conflate it with the *in-pod* MCP server under `worker/internal/mcp` — that one is a
loopback, south-facing forwarder inside the env pod (D074). This is a different component, in the
opposite direction.

## Environment

- This app lives under `mcp-server/` (uv project `kubecoder-mcp`) in the `/work/KubeCoder` monorepo —
  one uv workspace (Python 3.13); shared wire models come from `packages/kubecoder-contracts`. It is
  the first Python MCP-SDK (`mcp`) consumer in the repo. The root `CLAUDE.md` and root `docs/` apply.
- Work scoped to `mcp-server/`, commit to the single shared repository.

## Specs + docs

Slice artifacts + design live in `../KubeCoderSpecs` (slice `slices/076_kubecoder_mcp_server/`;
consumed contract: `api/controller-api.md` ①). This subproject's design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until its
doc reflects it. The **MCP-north tool surface is not one of the `api/*.md` ①②③ contracts** — it is
documented here in `docs/`, sourced in the adapter code against the MCP SDK (CT-21).

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live in
`mcp-server/tests/`; the MCP surface is exercised through the **real MCP protocol** (in-memory + real
Streamable-HTTP transport), and the controller boundary through an `httpx.MockTransport`. Patterns:
[`docs/testing.md`](docs/testing.md).

## Verification commands

```bash
uv run ruff check .        # lint/format pipeline — must be clean before committing
uv run pytest mcp-server   # this app's tests
uv run pytest              # the full workspace suite
```
