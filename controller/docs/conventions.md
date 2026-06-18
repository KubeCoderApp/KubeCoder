# Conventions — controller architecture

How the controller is wired. Every claim below points at the file that establishes it; read
that file before changing the pattern.

## Layering: request → service → k8s client

The REST routes are thin. `app.py:create_app` defines the FastAPI routes; each route delegates
to a service on the `ControllerContext` and returns a `kubecoder_contracts` model — it holds
no business logic. The layers:

- **API layer** — `app.py` (routes, status codes, `Location` headers), `auth.py` (bearer
  dependency), `errors.py` (problem+json handler). Routes do *no* k8s/disk work directly.
- **Service layer** — `environment_service.py` (create/stop/start/delete orchestration),
  `tunnel.py` (the per-env worker proxy), `repos.py` (GitHub discovery), `capacity.py` (the
  admission gate + `/capacity`), `store.py` (the `Environment` projection),
  `podcomposer.py` (compose the per-env k8s objects), `storage.py` (the ZFS folder tree).
- **Infrastructure layer** — `k8s.py` (the only place that touches `CoreV1Api`),
  `gitclient.py`, `worker_client.py`, `metadata.py` (the `metadata.json` + recents store),
  `live.py` (the watch's in-memory cache), `events.py` (emitter + reconciler), `watch.py`.

`context.py:build_context` is the single composition root that wires all of this; tests build
the same shape from fakes (`conftest.make_context`). Add a dependency → thread it through
`build_context` and the context dataclass, don't reach for a global or a singleton.

## Reconcile-from-cluster — no database (D019/D046)

There is **no database**. An `Environment` is reconstructed on every read from three sources
(`store.py`):

1. `metadata.json` on ZFS → identity (`envId`/`repo`), `createdAt`, and the desired-op marker
   (`create|start|stop|delete`); plus a recorded `lastError`. That op marker is the *only*
   controller-managed lifecycle state (`metadata.py`).
2. the on-disk `.kubecoder/config.yaml` manifest in the primary checkout → the env's *shape*
   (profile, services, ports, ref) — **read fresh every time** (`manifest_reader.py`,
   decision D045), so an ad-hoc edit takes effect on the next read.
3. the live pod/service from the watch cache (`live.py`) → phase/ready/node, LB IP/DNS; plus
   the worker's status file on ZFS (best-effort) for Claude/tunnel state — the controller
   **never** fetches status from the worker (D002).

`status` is a **pure** function of the op marker + the live pod (`status.py:derive_status`),
so a restart or a missed/duplicate watch event always re-derives the same value — there is no
stored status to drift. Keep it that way: don't persist derived state; derive it.

Every controller-created object carries exactly two labels — `app.kubernetes.io/managed-by:
kubecoder` and `homelab.local/env-id: <env-id>` (`constants.py:env_labels`). The watch and all
reconstruction select on `MANAGED_SELECTOR`; per-env object names are derived from the env-id
(`naming.py`). A new per-env object MUST carry these labels or it becomes invisible to the
controller.

## The watch is the single source of live state (D002)

`watch.py:WatchLoop` runs a daemon thread per resource (pods, services) doing `list → watch →
relist`, feeding normalised snapshots into `live.LiveCache`. An initial synchronous resync
warms the cache before `/readyz` flips ready (`context.readiness`); a dropped stream self-heals
with a fresh list. Reads go through the cache, never a fresh k8s `get` in the request path.
After each cache change the loop calls back into the event reconciler.

## Async create/lifecycle (Phase 3b)

`environment_service.py` is the mutating half of surface ①. The shape of every mutating op:
**validate synchronously** (repo format → namespace whitelist → admission gate), return a
`202` with the env in its pending state, then run the slow work on a worker thread
(`executor.submit(self._bring_up, ...)`). Bring-up is shared by create and start: clone repos
(the controller clones onto ZFS itself — D045; the worker never clones), ensure/drop the
default manifest (D060), follow a `ref:` default-branch redirection on a fresh clone (D027),
compose the per-env objects, and apply them. A pre-pod failure is *recorded* on metadata
(status `error`), never raised. The watch drives convergence to `running`.

## Event emission against the contract (surface ②)

Events conform to `../KubeCoderSpecs/api/controller-events.md`. `events.py` has two
collaborators:

- **`EventReconciler`** — the single chokepoint that turns *status transitions* into events.
  The watch and the lifecycle service both call `reconcile(env_id)` after they change an env;
  it re-derives status, compares to the last value emitted for that env, and emits on a
  change. On startup it *baselines* current statuses without emitting (so a restart doesn't
  re-announce running envs). `environment.deleted` is emitted directly (the folder is gone, so
  status can't be re-derived). Emit events **only** through this reconciler — don't construct
  envelopes in a service.
- **`EventEmitter`** — queued, retried, at-least-once fan-out to every callback URL with
  `Authorization: Bearer <callback-secret>`. A background thread drains the queue so a slow
  sink never blocks the watch or the request path; events are idempotent by `id` (a uuid),
  retried with backoff, then dropped (the bot reconciles via `GET /environments` — D024/D025).

## Shared wire models — `kubecoder-contracts`

The request/response and event bodies are **not** defined in the controller; they live in the
`kubecoder-contracts` workspace package (`packages/kubecoder-contracts`) and are imported
(`from kubecoder_contracts import Environment, CreateEnvironmentRequest, EventEnvelope,
ProblemType, ...`). They derive from `CamelModel` (snake_case fields ↔ camelCase JSON), so the
wire stays camelCase automatically. A contract change is a change to that shared package +
every consumer (bot, worker) in the same commit — the clean-refactor rule applies across app
boundaries. The controller's own config models (`config.py:ConfigModel`) are a separate,
camelCase-keyed family for the chart-delivered config file, not wire models.

## ESO-projected secrets (D031)

Secrets are never copied. The per-env control-token Secret holds only the control token
(`podcomposer.py:_control_secret`); catalog secrets (`GH_TOKEN` by github level, the manifest's
named secrets) are projected **by reference** via `secretKeyRef` into the ESO-materialised
catalog Secret (`_catalog_ref`, named by `settings.catalog_secret_name`). Don't read a catalog
secret's value into the controller; reference it.

## Per-hop bearer auth

Each surface authenticates independently:

- **Inbound (surface ①)** — `auth.py` enforces `Authorization: Bearer <api-token>`
  (`settings.api_token`, the ESO `KUBECODER_API_TOKEN`) with a constant-time compare; health
  probes (`/healthz`, `/readyz`) are open. A missing token rejects everything.
- **Outbound events (surface ②)** — the emitter sends the callback secret (above).
- **Controller → worker (surface ③)** — `tunnel.py` reads the per-env control token back from
  the env's Secret (the controller generated it at bring-up but keeps no copy — no DB) and
  sends it to the worker on the pod IP + control port (`podcomposer.CONTROL_PORT = 44555`).

There is **no** worker→controller surface; the controller never calls the worker except the
tunnel proxy.

## anyio / async

The app is async FastAPI + uvicorn, but the `kubernetes` client and disk I/O are **blocking**.
Run blocking work off the event loop with `anyio.to_thread.run_sync` at the call site — see
`app.py` (every route that touches the store/k8s) and `tunnel.py` (`_resolve` runs off-thread,
the worker `httpx` call is awaited directly). Do not call a blocking k8s/disk function directly
from an `async def` route. The event emitter and the watch run on their own plain threads (not
anyio), drained/joined from the app lifespan (`app.py:lifespan`).
