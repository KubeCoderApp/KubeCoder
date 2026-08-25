# Component topology

What KubeCoder is made of, which component calls which, and the directional rules that keep the call
graph legible. The surfaces those calls ride are [wire-surfaces.md](wire-surfaces.md).

## The components

| Component | What it is |
| --- | --- |
| **controller** | The FastAPI control plane — "the brain." Owns all orchestration and every Kubernetes call; reconciles env state from cluster objects labelled `homelab.local/env-id` ([no-database.md](../conventions/no-database.md)). |
| **worker** | The in-pod agent, one per env pod, serving the control API ③ (D001) — one static **Go** binary that is six programs selected by its own argv[0] basename: the **env daemon** (`worker`) serving surface ③, the **exec daemon** (`cexecd`) every tool sidecar runs as its container command, the **build daemon** (`kanikod`) the image-builder sidecar runs as its own, the operator/agent **`kc`** CLI, and the `cexec` and `kaniko` clients that reach those two socket daemons ([binary-modes.md](../../worker/docs/binary-modes.md)). |
| **bot** | The Telegram menu adapter (python-telegram-bot). Holds no business logic; renders a click-first menu and reconciles env state from the controller. |
| **mcp-server** | The north-facing **MCP adapter** (D151) — a Python sibling of the bot that turns an autonomous MCP client's tool calls into the same surface-① calls the bot makes ([adapter-shape.md](../../mcp-server/docs/adapter-shape.md)). Its own chart Deployment. Not the in-pod loopback MCP server (D074), which faces south. |
| **kubecoder-contracts** | The shared Pydantic wire models — the executable counterpart of the three `api/*.md` contracts. Imported directly by the controller, bot and adapter; projected into Go for the worker ([go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)) and into TypeScript for the extension ([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). |
| **vscode-extension** | A KubeCoder-owned VS Code **workspace** extension. It carries the env pod's state into the window attached to it — the pod's sessions off the worker's localhost surface, this env's warnings off surface ①, which it also calls to restart or stop the environment when the operator asks (D101). |

## The call graph

```
operator (Telegram)                             autonomous MCP client
      │ taps menu buttons                            │ MCP tool calls
      ▼                                              ▼
    bot ──────① REST──────▶ controller ◀─────① REST───── mcp-server
        ◀─────② events─────   │  ▲
                              │  └──── ① REST, own env only ──────┐
             ③ REST + ③ SSE   │                                   │
                 + k8s watch  ▼                                   │
        ┌── env pod ──────────┬─────────────────────────────┐     │
        │  worker daemon ◀─── localhost ─── kc CLI          ┼─────┤
        │        ▲                                          │     │
        │        └───────── localhost ─── vscode-extension  ┼─────┘
        └───────────────────────────────────────────────────┘
```

The bot both calls ① and receives controller events on its `POST /callbacks` sink ②; the mcp-server is
a second north client of ① with **no** ② sink, its caller polling for outcomes instead. Inside the
pod, `kc` and the VS Code extension reach the daemon over its unauthenticated loopback listeners —
and both also call ① for the environment they run in.

## The daemon originates nothing; the controller pulls (D002)

Nothing in the worker's serve path imports `internal/controllerclient`, so the long-lived daemon never
dials the controller and never needs to know where its controller is. The controller pulls instead:

- **Env and pod state** from its Kubernetes **watch** of pods and Services labelled `homelab.local/env-id`
  ([watch.md](../../controller/docs/state/watch.md)) — never from a worker callback.
- **Live in-pod detail** (setup progress, sessions, tunnel) by *calling* the worker's `GET /status`
  on ③ into an in-memory cache, so a running env with a cache entry projects that detail while a
  stopped or unreachable env has none.
- **"Setup complete" is pod Readiness**, not a callback: `GET /readyz` answers 503 until setup
  finishes ([surface-3.md](../../worker/docs/api/surface-3.md)).

The one **server→client** channel — the worker's `GET /notifications` SSE stream (D074/D097) — is
still a stream the *controller* dials, and its payload-less poke means "re-read `/status`" rather than
carrying data ([notifications.md](../../controller/docs/surfaces/notifications.md)).

## An in-pod client calls surface ① for its own env (D101)

The rule is about the **principal**, not about which in-pod binary holds it: a client acting for the
environment it runs in dials the controller's inbound REST API, while the daemon does not. Two
clients hold that principal: the `kc` verbs `env restart`, `env stop`, `env rename`, `env describe`,
`status` and `catalog`, through `internal/controllerclient`; and the VS Code extension, on its own
HTTP client, holding one stream of its env's pushed state for the life of the window
([environment-warnings.md](../../vscode-extension/docs/environment-warnings.md)) and restarting or
stopping the environment when the operator asks. Between them they reach `POST /environments/{envId}/restart`,
`POST /environments/{envId}/stop`, `POST /environments/{envId}/rename`,
`GET /environments/{envId}`, `GET /environments/{envId}/state` and `GET /catalog`.

They present the per-env **self-action token** `KUBECODER_ENV_TOKEN`, shaped `"<env-id>.<secret>"`,
minted on first create and **reused** across later bring-ups rather than rotated (D128), and
delivered alongside the controller's base URL — **never** the surface-③ control token the daemon
validates, which is a separate credential travelling the other way.
`kc catalog` presents no token at all, `GET /catalog` being an open route (D182). The controller
resolves the bearer to an **env-scoped principal** authorized only on its own env's whitelisted
self-actions — the in-pod verb set `restart`, `stop`, `rename`, `read` — and default-denied
everywhere else, so what an in-pod client can reach is bounded by that guard rather than by which
program it is
([controller auth.md](../../controller/docs/architecture/auth.md), D102/D184).

This refines the rule above rather than breaking it: the action still crosses the one orchestration
boundary (D043) instead of mutating cluster state from inside the pod, and the server half stays
pull-only. A **daemon**-path controller call would be the design change.

## The worker daemon's on-disk state is private (D099)

The daemon's durable state — the session registry `runtime-state.json` — lives under the
fixed-literal mount `/var/lib/kubecoder-worker`, backed by the per-env `<env-id>/state` directory
([registry-and-tmux.md](../../worker/docs/sessions/registry-and-tmux.md)). The controller owns that
directory's *lifecycle* (provision and chown at create, preserve across restarts, wipe on reset,
remove on delete) and never reads its *contents*: there is no worker status file, and every
cross-component read goes through the worker's own endpoints.

## The north adapters reach everything through ① alone

Neither adapter touches Kubernetes, OpenBao, or a worker. For the **bot**, surfaces ① and ② are its
whole world (D040) and operator authentication is a Telegram user-id allowlist
([controller-client.md](../../bot/docs/runtime/controller-client.md)). The **mcp-server** keeps the
same discipline over ① alone (D151), holding a credential of its own that is as unrestricted as the
bot's — so the bearer it enforces on its own inbound `/mcp` requests is the entire boundary in front
of that credential ([authorization.md](../../mcp-server/docs/authorization.md)).

The controller is correspondingly the only component that talks to the cluster and to a worker, which
makes it the leading subproject: a wire-contract change ripples outward from it
([api-boundary.md](../../controller/docs/architecture/api-boundary.md)).
