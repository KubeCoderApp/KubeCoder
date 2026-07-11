# MCP server documentation index

Topic-area documentation for the KubeCoder north-facing MCP adapter (`mcp-server/`). This file is a
pure fan-out: each entry links a topic area with a one-line description. Read the file for the area
you're working in.

- [conventions.md](conventions.md) — the adapter's structural conventions: the pure-adapter
  discipline (bot's twin, D043/D151), the `ControllerClient` (surface ①) usage, the tool-family
  registration structure (env + project + the session lifecycle/headless-drive family with its
  identity, status/mode, start-cwd, and headless-guard bridges), the response long-poll's dedicated
  streaming client, the Streamable-HTTP transport shape, and the config the pod environment provides.
- [authorization.md](authorization.md) — the two-leg authorization story: the **south** leg (adapter
  → ① operator token) and the flagged **north** leg (MCP client → adapter inbound auth), plus the
  full env-var contract the chart's deployment tail provides.
- [testing.md](testing.md) — how the adapter is tested: the real-MCP-protocol harnesses (in-memory
  + real Streamable-HTTP), the `httpx.MockTransport` controller boundary, and what "covered" means.

## Maintaining this index

When you add a new topic-area doc under `docs/`, add a one-line entry here. Keep this file a pure
fan-out — descriptions only, no prose that belongs in the topic files themselves. When a convention
changes, update the topic file, not this index.
