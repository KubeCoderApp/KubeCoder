# KubeCoder — API surfaces

KubeCoder is three apps with two wire contracts between them. This directory is the
**complete, authoritative description** of those contracts — Markdown reference docs, not an
OpenAPI document ([D006](../../../KubeCoderSpecs/decisions.md#d006)). All orchestration goes through the controller
API boundary ([D043](../../../KubeCoderSpecs/decisions.md#d043)).

There are exactly **two surfaces**, separated by direction and trust boundary
([D007](../../../KubeCoderSpecs/decisions.md#d007)):

| # | Surface | Direction | Producer → Consumer | Doc |
|---|---|---|---|---|
| 1 | **Controller REST API** | inbound (north) | bot, mcp-server, in-pod clients → controller | [`controller-api.md`](controller-api.md) |
| 3 | **Worker REST API** | inbound (south) | controller → worker | [`worker-api.md`](worker-api.md) |

The numbers are stable anchors, so ② is a gap rather than a renumbering: the controller→bot
callback surface it named is gone, and what replaced it — a fleet-wide stream the client
subscribes to — is part of surface ①. Nothing is pushed north; every northbound connection is
dialled by the client that reads it. There is deliberately **no worker→controller surface**
([D002](../../../KubeCoderSpecs/decisions.md#d002)).

## Contract style

These docs state the surface: routes, payloads, status codes, and the deciding condition for each
behavior — ideally the code's own predicate ("409 iff the env's status is not `running`"). No
worked examples, no mode-by-mode narratives, no cross-repo illustrations. Every
extra sentence is a claim later changes must keep true, and the docs' actual readers — the planning
and review agents — verify against code and tests anyway; narrative depth has no consumer.

## The picture

```
   operator (Telegram)
        │  taps menu buttons / types a repo name
        ▼
   ┌─────────┐   ① REST calls, and the ┌──────────────┐  mounts the ZFS share; env pods
   │   bot   │ ─────────────────────▶ │  controller  │  share one durable ZFS home (no CephFS)
   │         │ ◀───────────────────── │   (brain)    │
   └─────────┘   fleet stream it opens └──────────────┘
                                            │ ③ REST (per-env control token,
                                            │     pod IP, private control port)
                                            ▼
                                      ┌──────────────┐   Claude in tmux + headless,
                                      │   worker     │   code-tunnel  (mounted in, D121)
                                      │  (env pod)   │ + native service sidecars (own readiness)
                                      └──────────────┘
                                            ▲
                                            │ operator connects in (ssh, or the tunnel → tmux)
```

- **bot** — a menu adapter; touches no Kubernetes and no OpenBao
  ([D040](../../../KubeCoderSpecs/decisions.md#d040)). Surface ① is its whole world: the calls it makes and the fleet
  stream it subscribes to run over that one surface, and its only inbound HTTP is its health
  probes.
- **controller** — owns all orchestration: serves ①, drives the worker over ③, clones the
  repos ([D045](../../../KubeCoderSpecs/decisions.md#d045)), and mounts the ZFS share every env pod shares as one
  durable home `/home/<user>` ([D061](../../../KubeCoderSpecs/decisions.md#d061)). Env/pod state comes from its **k8s
  watch** plus ③ — never a worker callback.
- **worker** — serves ③ for on-request, in-pod actions; reads its per-env configuration from a
  mounted ConfigMap + env it does not fetch ([D003](../../../KubeCoderSpecs/decisions.md#d003)). Its scope is set up,
  launch and resume Claude sessions, and run the tunnel ([D033](../../../KubeCoderSpecs/decisions.md#d033)). Service
  sidecars are native containers with their own readiness — the worker does not resurface them. It
  also supervises the env's `sshd`, whose host identity the controller pushes over ③.

## Cross-cutting conventions (all REST surfaces)

### Transport & versioning
- HTTP/1.1, JSON bodies (`application/json; charset=utf-8`).
- **No versioning, no `/v1` prefix.** Paths are bare (`/environments`,
  `/capabilities/code-tunnel`). These APIs are internal to the pod network,
  deployed as a set, and freely breaking — a controller/worker skew is resolved by
  restarting the pod on the new image ([D026](../../../KubeCoderSpecs/decisions.md#d026)).
- Times are RFC 3339 UTC (`2026-06-16T18:30:00Z`). Memory/CPU are Kubernetes
  quantity strings (`"8Gi"`).

### Authentication
Each hop carries a bearer token; tokens are **not** shared across hops — and no two **named
clients** share one either, each holding its own opaque credential. Hop ①'s other token names an
*env*, not a client, so every in-pod client of that env presents the same one
([D101](../../../KubeCoderSpecs/decisions.md#d101)).

| Hop | Token | Source |
|---|---|---|
| named client → controller (①) | that client's own **opaque** credential | one ESO leaf via the chart for the static clients; minted by the controller and held hashed on its share for the rest ([`controller-api.md`](controller-api.md)) |
| in-pod client → controller (①) | **per-env** self-action token | controller-generated per env, in the env Secret ([D102](../../../KubeCoderSpecs/decisions.md#d102)) |
| controller → worker (③) | **per-env** control token | controller-generated per env, in the env Secret ([D004](../../../KubeCoderSpecs/decisions.md#d004)) |
| operator → bot | n/a | Telegram user-id allowlist ([D040](../../../KubeCoderSpecs/decisions.md#d040)) |

`Authorization: Bearer <token>`. Absent, unparseable or unrecognized → `401`
(`type: unauthenticated`) — a token minted for another hop is simply unrecognized here, so it is a
`401`, never a `403`. `403` (`type: forbidden`) is reserved for a bearer the surface **does**
recognize being used outside what it authorizes (surface ①'s per-env self-action principal — see
[`controller-api.md`](controller-api.md)). The controller has **no** OpenBao
identity of its own — the secret *catalog* is materialised by ESO and projected
into env pods by reference ([D031](../../../KubeCoderSpecs/decisions.md#d031)).

### Errors — RFC 9457 problem+json
Every non-2xx a surface **raises** carries `Content-Type: application/problem+json`:

```json
{
  "type": "admission-blocked",
  "title": "node srvk8s4 is at its environment limit",
  "status": 409,
  "node": "srvk8s4", "runningEnvironments": 5, "maxEnvironments": 5,
  "overflowEnvironments": 0, "overflowSlots": 1, "exemptEnvironments": 0
}
```

Not every non-2xx is one. Known non-problem answers on surface ①: its router refuses a path or a
method no route matches before any handler runs, answering `application/json` `{"detail": …}` with
no slug; `GET /readyz` answers the readiness document on `503`; and the three open redirects answer
a bare `404` with no body ([`controller-api.md`](controller-api.md)). Surface ③ has the same router
departure: the worker's mux is unwrapped, so a path or a method no route matches gets Go's own
`text/plain` `404 page not found`, or a bodiless `405` — neither carries a slug. The controller's
own slug catalog and the rules for writing a problem are in
[`controller/docs/architecture/errors.md`](../../controller/docs/architecture/errors.md).

`type` is a stable slug. Canonical slugs: `unauthenticated`, `forbidden`,
`not-found`, `environment-unreadable`, `validation-error`, `namespace-not-whitelisted`,
`admission-blocked`, `conflict`, `name-conflict`, `worker-unreachable`,
`github-unreachable`, `secret-catalog-unavailable`, `capability-unavailable`,
`session-busy`, `file-too-large`, `path-outside-work`, `not-a-file`, `not-a-directory`,
`editor-token-refused`, `editor-unreachable`, `internal` — the `ProblemType` enum, projected to Go
with the rest of the closure. The two `editor-` slugs are the worker's editor gate's, which is not
surface ③ ([`worker-api.md`](worker-api.md#the-editors-gate)).
Extension members are documented where each `type` is used.

A `validation-error` carries an `errors` extension — the list of failing fields as
`[{loc, msg, type}]` (the pydantic error projection; raw `input`/`ctx` are omitted).

### Idempotency
`stop`, `start` and `kill` are naturally idempotent — a no-op against the target state answers
`200` with the unchanged resource, not an error. `delete` is the exception: an already-gone env is
a `404`, which its caller treats as success.

### Async operations & state
Operations that provision or tear down return **`202 Accepted`** with the current `Environment` —
immediately, unless the call carries a `wait`, which holds it until the environment is there or its
budget runs out ([controller-api.md](controller-api.md#the-wait-query--holding-a-call-until-the-environment-is-there));
the terminal outcome arrives as a state frame on surface ①'s fleet stream, and is always observable
by polling. The one synchronous refusal is the admission gate (`409`,
[D023](../../../KubeCoderSpecs/decisions.md#d023)).

### Listing
List endpoints return `{ "items": [ … ] }` — except `GET /environments`, whose envelope carries a
second key naming the envs it could not project ([`controller-api.md`](controller-api.md)). Env
counts are small; `/repos` is large (~350) and **not cached** — fetched per request, paginated +
sorted ([D047](../../../KubeCoderSpecs/decisions.md#d047)).

### Health
Every service exposes `GET /healthz` (liveness) and `GET /readyz` (readiness),
unauthenticated, used by Kubernetes probes.

## The internal input contract (controller → worker, non-HTTP)
Beyond surface ③, the controller drives the worker declaratively through a per-env
**ConfigMap** + pod-spec **env** (with secret env vars projected by `secretKeyRef`
from the ESO catalog Secret, [D031](../../../KubeCoderSpecs/decisions.md#d031)) and a per-env **Secret**
holding the control token, the self-action token and the controller's own checksum key, which no
container receives. That contract is documented with the worker API in
[`worker-api.md`](worker-api.md#worker-input-contract-mounted).
