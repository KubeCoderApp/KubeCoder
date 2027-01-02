# Component topology

What KubeCoder is made of, which component calls which, and the directional rules that keep the call
graph legible. The surfaces those calls ride are [wire-surfaces.md](wire-surfaces.md).

## The components

| Component | What it is |
| --- | --- |
| **controller** | The FastAPI control plane — "the brain." Owns all orchestration and every Kubernetes call; reconciles env state from cluster objects labelled `homelab.local/env-id` ([no-database.md](../conventions/no-database.md)). |
| **worker** | The in-pod agent, one per env pod, serving the control API ③ (D001) — one static **Go** binary that is eight programs selected by its own argv[0] basename: the **env daemon** (`worker`) serving surface ③, the **exec daemon** (`cexecd`) every tool sidecar runs as its container command, the **build daemon** (`kanikod`) the image-builder sidecar runs as its own, the operator/agent **`kc`** CLI, the `cexec` and `kaniko` clients that reach those two socket daemons, and the **box init** (`sandboxinit`) a sandboxed headless session's commands start through, and the **policy render** (`renderpolicy`) an init container runs before the dev container starts ([binary-modes.md](../../worker/docs/binary-modes.md)). |
| **bot** | The Telegram menu adapter (python-telegram-bot). Holds no business logic; renders a click-first menu over the fleet it holds in memory, seeded from the controller and advanced by the state stream it subscribes to. |
| **mcp-server** | The north-facing **MCP adapter** (D151) — a Python sibling of the bot that turns an autonomous MCP client's tool calls into the same surface-① calls the bot makes ([adapter-shape.md](../../mcp-server/docs/adapter-shape.md)). Its own chart Deployment. Not the in-pod loopback MCP server (D074), which faces south. |
| **tunnel-reclaim** | The controller pod's dev-tunnel **reclaim actuator**: a loopback-only sidecar that runs `code tunnel unregister` for the one env's `code_tunnel.json` the controller posts it, and decides nothing itself ([controller-pod-containers.md](../platform/controller-pod-containers.md), [tunnel-reclaim/docs/index.md](../../tunnel-reclaim/docs/index.md)). |
| **kubecoder-contracts** | The shared Pydantic wire models — the executable counterpart of the `api/*.md` contracts. Imported directly by the controller, bot and adapter; projected into Go for the worker ([go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)) and into TypeScript for both extensions ([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). |
| **vscode-extension** | A KubeCoder-owned VS Code **workspace** extension. It carries the env pod's state into the window attached to it — the pod's sessions off the worker's localhost surface, this env's warnings off surface ①, which it also calls to restart or stop the environment when the operator asks (D101). |
| **vscode-desktop** | A KubeCoder-owned VS Code **UI** extension, running on the operator's own machine. It holds the whole fleet in its own Activity Bar panel and carries its verbs, calling surface ① as a named client bearing an operator credential — so unlike every other in-window client it is not scoped to one environment, and it works in a window attached to none ([vscode-desktop/docs/index.md](../../vscode-desktop/docs/index.md)). |

## The call graph

```
operator (Telegram)   operator (local VS Code)   autonomous MCP client
      │ taps buttons         │ presses rows            │ MCP tool calls
      ▼                      ▼                         ▼
    bot            vscode-desktop                  mcp-server
      │ ① REST + ① SSE  │ ① REST + ① SSE                │ ① REST
      └────────────┬────┴───────────────────────────────┘
                   ▼
              controller
                   │  ▲
                   │  └──── ① REST, own env only ───────┐
    ③ REST + ③ SSE │                                    │
      + k8s watch  ▼                                    │
   ┌── env pod ────────────────────────────────────┐    │
   │  worker daemon ◀─── localhost ─── kc CLI      ┼────┤
   │        ▲                                      │    │
   │        └────── localhost ─── vscode-extension ┼────┘
   └───────────────────────────────────────────────┘
```

The bot reaches the controller over ① alone — the calls it makes, plus the fleet-wide state stream
it dials and holds. The **vscode-desktop** extension is a second such client, holding the same
fleet-wide stream from the operator's own machine rather than from the cluster; it is the only ①
client that is neither a chart Deployment nor in-pod. The mcp-server is a third north client of ①
that opens no stream, its caller polling for outcomes instead. Inside the pod, `kc` and the in-pod
VS Code extension reach the daemon over its unauthenticated loopback listeners — and both also call
① for the environment they run in. The controller also calls tunnel-reclaim, a sidecar in its own
pod, over pod loopback — a private exchange, not a wire surface
([tunnel-reservations.md](../../controller/docs/lifecycle/tunnel-reservations.md)). Another sidecar
there calls the controller: where the deployment hands the `manual` container no address of
KubeCoder's, it asks ①'s open `GET /address` for it
([own-address.md](../../controller/docs/architecture/own-address.md)).

The two extensions can share one window, and one call crosses between them there: the desktop
extension's session attach invokes a command the in-pod extension contributes, routed by VS Code
across the window's two extension hosts. That is a host mechanism inside one window and rides no
wire surface at all
([vscode-desktop/docs/sessions.md](../../vscode-desktop/docs/sessions.md)).

## The daemon originates nothing; the controller pulls (D002)

Nothing in the worker's serve path imports `internal/controllerclient`, so the long-lived daemon never
dials the controller and never needs to know where its controller is. The controller pulls instead:

- **Env and pod state** from its Kubernetes **watch** of pods and Services labelled `homelab.local/env-id`
  ([watch.md](../../controller/docs/state/watch.md)) — never from a worker callback.
- **Live in-pod detail** (setup progress, sessions, tunnel) by *calling* the worker's `GET /status`
  on ③ into an in-memory cache, so a running env with a cache entry projects that detail while a
  stopped or unreachable env has none. The env's Claude Code **session set** is the one piece of that
  detail that survives its pod, and it survives on the worker's own disk: where the live path cannot
  answer, the controller reads the registry the worker persisted (D099 as narrowed, below).
- **"Setup complete" is pod Readiness**, not a callback: `GET /readyz` answers 503 until setup
  finishes ([surface-3.md](../../worker/docs/api/surface-3.md)).

The one **server→client** channel — the worker's `GET /notifications` SSE stream (D074/D097) — is
still a stream the *controller* dials, and its payload-less poke means "re-read `/status`" rather than
carrying data ([notifications.md](../../controller/docs/surfaces/notifications.md)). It fires on every
change to that document, a Claude turn boundary included.

## Nothing is pushed north; the client subscribes and decides (D225)

The controller opens no connection to a north client. State reaches one down a stream that client
dialled — the fleet-wide `GET /stream` the bot holds
([fleet-stream.md](../../controller/docs/surfaces/fleet-stream.md)), the per-env
`GET /environments/{envId}/state` an in-pod client holds
([env-state-stream.md](../../controller/docs/surfaces/env-state-stream.md)) — and what rides it is
the projected `Environment`, never a display word, a severity, or a judgement that a human should be
told. Working that out is the **client's**, against the state it holds: the bot seeds a baseline with
`GET /environments` on every connect and announces the changes it then observes; the in-pod
extension folds the same change into the status-bar surface of the window attached to that env
([environment-warnings.md](../../vscode-extension/docs/environment-warnings.md)); and the desktop
extension re-renders its tree and announces nothing at all — several open windows would otherwise
each announce the same change
([vscode-desktop/docs/conventions.md](../../vscode-desktop/docs/conventions.md)).

Deciding it at the client is what makes alert-worthiness **per seat** — one observed failure is one
Telegram alert in each of the bot's alerts chats and a marker in each window attached to that env, rather than one broadcast whose
audience the controller would have to guess. It also leaves a client reachable without being
addressable: no Service, no inbound route, no credential the controller holds.

The accepted cost is that a change no client observed is never announced by that client. One that was
restarting, or whose stream coalesced a flip and its reversal into a single frame, adopts the result
silently.

## A read fault withholds an environment; no north surface renders it as gone (D248)

A record that is on the share and would not read is a **withheld** environment, and the controller
says so on every answer that could otherwise be mistaken for absence: the fleet list names the
withheld env-ids in `unprojectable` beside `items`, the env resource's two `read` routes answer
`503 environment-unreadable` where the record is present rather than the `404` that means no record
([errors.md](../../controller/docs/architecture/errors.md)), and the reconciler announces no
departure (D238).

A client either honours that or undoes it. The class is per call and `gone` frames never replay, so a surface that reads absence out of it buries a live environment behind a deletion
nothing afterwards corrects. The shape is each surface's own, in the smallest form it has — the
bot's list names the withheld ids in its text
([button-rows.md](../../bot/docs/ux/button-rows.md)), the MCP tool hands the agent the envelope
whole rather than its `items` ([tool-surface.md](../../mcp-server/docs/tool-surface.md)), the
desktop panel keeps the row and the session set it already holds
([fleet-state.md](../../vscode-desktop/docs/fleet-state.md)) — but the rule is not: no north
surface renders a withheld environment as gone, and none invents one it never held, because an id
is not a projection.

## An in-pod client calls surface ① for its own env (D101)

The rule is about the **principal**, not about which in-pod binary holds it: a client acting for the
environment it runs in dials the controller's inbound REST API, while the daemon does not. Two
clients hold that principal: the `kc` verbs `env restart`, `env stop`, `env rename`, `env check`,
`env describe`, `status`, `catalog` and `timer create` / `list` / `delete`, through `internal/controllerclient`; and
the in-pod VS Code extension, on its own HTTP client, holding one stream of its env's pushed state
for the life of the window
([environment-warnings.md](../../vscode-extension/docs/environment-warnings.md)) and restarting or
stopping the environment when the operator asks. The **desktop** extension is not one of them: it
runs on the operator's machine, holds no per-env token, and calls ① as a named operator client with
the fleet-wide reach that principal has. Between them they reach
`POST /environments/{envId}/restart`, `POST /environments/{envId}/stop`,
`POST /environments/{envId}/rename`, `POST /environments/{envId}/manifest-check`,
`GET /environments/{envId}`, `GET /environments/{envId}/state`,
`GET /environments/{envId}/image-drift`,
`GET` and `POST /environments/{envId}/timers`, `DELETE /environments/{envId}/timers/{timerId}` and
`GET /catalog`.

They present the per-env **self-action token** `KUBECODER_ENV_TOKEN`, shaped `"<env-id>.<secret>"`,
minted on first create and **reused** across later bring-ups rather than rotated (D128), and
delivered alongside the controller's base URL — **never** the surface-③ control token the daemon
validates, which is a separate credential travelling the other way.
`kc catalog` presents no token at all, `GET /catalog` being an open route (D182). The controller
resolves the bearer to an **env-scoped principal** authorized only on its own env's whitelisted
self-actions — the in-pod verb set `restart`, `stop`, `rename`, `read`, `timers`, `check` — and
default-denied
everywhere else, so what that token reaches is bounded by that guard rather than by which program
presents it
([controller auth.md](../../controller/docs/architecture/auth.md), D102/D184).

This refines the rule above rather than breaking it: the action still crosses the one orchestration
boundary (D043) instead of mutating cluster state from inside the pod, and the server half stays
pull-only. A **daemon**-path controller call would be the design change.

An in-pod client can hold a **second** principal, and it is not surface ① at all. An environment
granted the `fleetAdmin` capability carries the north MCP adapter's endpoint and its static shared
bearer on its dev container, and the Claude the worker launches there calls the adapter with them
([adapter-shape.md](../../mcp-server/docs/adapter-shape.md), D151) — fleet-wide reach, everything
that adapter's tool surface exposes on any environment, because its north gate admits a token rather
than an environment ([authorization.md](../../mcp-server/docs/authorization.md), D242).
The two credentials are separate and neither widens the other: the self-action token keeps the
whitelist above (D102/D184), and an environment without the capability is handed no adapter bearer —
the gate is what an ungranted pod meets, there being no NetworkPolicy doing that job. The daemon
uses neither credential and dials neither (D002); the fleet caller is the Claude process, the same
one the loopback worker MCP server serves (D074). The adapter it calls still reaches nothing but ①
(D043), so a fleet action crosses the same single boundary a self-action does.

## The worker daemon's on-disk state is private (D099)

The daemon's durable state — the session registry `runtime-state.json` — lives under the
fixed-literal mount `/var/lib/kubecoder-worker`, backed by the per-env `<env-id>/state` directory
([registry-and-tmux.md](../../worker/docs/sessions/registry-and-tmux.md)). The controller owns that
directory's *lifecycle* (provision and chown at create, preserve across restarts, wipe on reset,
remove on delete) and **writes nothing** into it: there is no worker status file, and every
cross-component read goes through the worker's own endpoints **while there is a worker to ask**.

The registry is the one read the controller takes there, and that last clause is its whole scope: it
is the durable source for the single piece of worker detail that outlives the pod — the env's session
set — so the controller reads it, and nothing else in the directory, for an env it holds no
worker-status entry for
([status-derivation.md](../../controller/docs/state/status-derivation.md)). While a worker answers
the directory is not read at all, and the worker stays its sole writer.

## The north adapters reach everything through ① alone

Neither adapter touches Kubernetes or a worker. For the **bot**, surface ① is its whole
world (D040) and operator authentication is a Telegram user-id allowlist
([controller-client.md](../../bot/docs/runtime/controller-client.md)). The **mcp-server** keeps the
same discipline over ① alone (D151), holding a credential of its own that is as unrestricted as the
bot's — so the gate it enforces on its tool surface is the entire boundary in front of that
credential ([authorization.md](../../mcp-server/docs/authorization.md)). What it answers
unauthenticated beside that surface reaches nothing on ①.

The controller is correspondingly the only component that talks to the cluster and to a worker, which
makes it the leading subproject: a wire-contract change ripples outward from it
([api-boundary.md](../../controller/docs/architecture/api-boundary.md)).
