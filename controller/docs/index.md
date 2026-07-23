# Controller documentation index

Topic-area docs for the KubeCoder controller. This page is a pure fan-out — the design lives in the
linked files. Plan-writers survey this index to build the required-reading list for each plan.

## Process

- **[code-style.md](code-style.md)** — the ruff ruleset (py313, line 100, E/W/F/I/B/C4/UP),
  type-hint expectations, and the error-handling + logging patterns. *Required reading for every plan.*
- **[testing.md](testing.md)** — how `controller/tests/` is organized, the pytest conventions, and the
  `conftest.py` fixtures / `FakeCoreV1` / TestClient / `InlineExecutor` patterns that stand up the
  runtime with no cluster.

## Architecture (`architecture/`)

- **[architecture/api-boundary.md](architecture/api-boundary.md)** — the REST API as the orchestration
  boundary (D043): the route inventory, the 202-async + `Location` shape, and the two unauthenticated
  no-leak redirects — `tunnel/open` (D089) and the Headlamp `/logs/{envId}` link (D171).
- **[architecture/wiring.md](architecture/wiring.md)** — the `ControllerContext` composition root, the
  request→service→infrastructure layering, and the concurrency model (anyio off-thread + the
  plain-thread/asyncio subsystems + lifespan ordering).
- **[architecture/contracts.md](architecture/contracts.md)** — the shared `kubecoder-contracts` wire
  models vs the controller's own config models; a contract change is a cross-app refactor.
- **[architecture/auth.md](architecture/auth.md)** — per-hop bearer auth (D004): the constant-time
  inbound compare and the open routes.
- **[architecture/errors.md](architecture/errors.md)** — the problem+json error model, the
  `ProblemType` slug catalog, and validate-synchronously-then-record-async.

## State — the no-DB reconcile family (`state/`)

- **[state/reconcile-from-cluster.md](state/reconcile-from-cluster.md)** — no database (D019/D046): the
  four sources an `Environment` is rebuilt from, and the env-id label join key.
- **[state/storage-and-metadata.md](state/storage-and-metadata.md)** — the ZFS pool layout (the env
  folder's `home/`/`sidecars/`/`work/` tiers, D096), the `metadata.json` record (op / `opSetAt` /
  the stored `issues` list and its clear rules, atomic writes), and the recents MRU.
- **[state/status-derivation.md](state/status-derivation.md)** — the pure status truth table (D012), the
  curated `status_reason` rider, and setup suppression (D092).
- **[state/watch.md](state/watch.md)** — the k8s watch (D002): list→watch→relist into the cache, the
  self-heal + crash-only watchdog, and front-Service filtering.

## Lifecycle (`lifecycle/`)

- **[lifecycle/operations.md](lifecycle/operations.md)** — create/start/stop/delete/reset: validate-sync
  → 202 → async, and record-don't-raise failures.
- **[lifecycle/provisioning.md](lifecycle/provisioning.md)** — bring-up internals: the controller clones
  (D045), the default manifest (D060) + `ref:` redirect (D064), compose + apply order, token-stable
  re-drive (D128).
- **[lifecycle/gate.md](lifecycle/gate.md)** — the per-env lifecycle gate (D127): generation + short
  lock + single job slot, the three safe points + compensating delete, stop/kill short-lock-only, and
  the §6.6 lock-ordering rule.
- **[lifecycle/sync.md](lifecycle/sync.md)** — light-touch sync (D090, never pull/delete), the restart
  fingerprint, and the safe/partial/full mode gate.
- **[lifecycle/recovery.md](lifecycle/recovery.md)** — the pod-alive marker invariant and the two ways
  an env loses its pod: an **uncommanded departure** (evicted/deleted → `error` in seconds, notify,
  never auto-re-drive — D154, incl. the rule a future pod delete must obey) and a **stuck bring-up**
  (interrupted past grace → record an error for the operator to Retry — D2/D131).
- **[lifecycle/upgrade-roll.md](lifecycle/upgrade-roll.md)** — a new KubeCoder version restarts every
  running env (D156): the deployment-id stamp on each env pod, the boot compare (missing = stale), the
  four-gate predicate, why the roll goes through `stop`→`start` (D154's pod-delete rule), and the
  invariant-first failure posture (force-Kill escalation; a failed roll lands in `error`, never a
  silent `stopped`).
- **[lifecycle/admission.md](lifecycle/admission.md)** — the per-node environment count cap (D066) and
  the informational `/capacity` memory view.
- **[lifecycle/tunnel-reservations.md](lifecycle/tunnel-reservations.md)** — the persisted
  `code_tunnel.json` ledger and the `maxTunnels` cap, the reclaim sidecar (confirmation-gated
  unregister), the reaper (10-minute delayed delete + orphan sweep), the on-start recycle with the
  degrade-over-refuse warning, and the delete-before-wipe ordering (slice 105).

## Kubernetes (`kubernetes/`)

- **[kubernetes/imperative-client.md](kubernetes/imperative-client.md)** — `K8sClient` (D051):
  imperative per-env CRUD, the per-call timeout, the idempotent applies (terminating-pod wait,
  already-exists no-op, in-place Service reconcile), and the operation log — one line per mutation,
  plus the reads that decide a branch.
- **[kubernetes/pod-composition.md](kubernetes/pod-composition.md)** — composing the per-env objects:
  the shared home + overlays + ImageVolume, placement, the dev container, and service/tool sidecars
  (D029/D030/D078).
- **[kubernetes/build-toolchains.md](kubernetes/build-toolchains.md)** — the `shell`/`skipParityChecks`
  run properties, the per-tool tool-activation object, and the isolated `/work`-only build-tool
  (kaniko) shape that replaces D117 parity (D144).
- **[kubernetes/secrets-and-kubeconfig.md](kubernetes/secrets-and-kubeconfig.md)** — ESO-projected
  secrets by reference (D031) and the kubeconfig file projections + write grants (D085).
- **[kubernetes/exec-rbac.md](kubernetes/exec-rbac.md)** — the per-env exec SA/Role/RoleBinding scoped
  to the env's own pod (D077), granted via escalate/bind not exec (D080).
- **[kubernetes/https-offload.md](kubernetes/https-offload.md)** — the per-port HTTP→HTTPS edge-offload
  front Services (D086): the marker label and the set-reconcile.

## Surfaces (`surfaces/`)

- **[surfaces/events.md](surfaces/events.md)** — surface ② lifecycle events: the reconciler chokepoint
  (D024) and the at-least-once emitter (D025).
- **[surfaces/worker-client.md](surfaces/worker-client.md)** — surface ③ outbound: the worker control
  client (D004/D063) and the 502 mapping.
- **[surfaces/notifications.md](surfaces/notifications.md)** — surface ③ SSE subscriber (D074): the
  status-changed poke (D097), agent-notification re-emit, and clear.

## Configuration (`config/`)

- **[config/config-model.md](config/config-model.md)** — the chart-delivered config file (D058/D030),
  the startup guards, and the operational `Settings` env vars.
- **[config/repo-discovery.md](config/repo-discovery.md)** — live GitHub enumeration (D047), the fuzzy
  matcher (D076), private-repo enumeration + the default manifest (D060), and recents.

## Maintaining this index

When you add a topic-area doc under `docs/`, add a one-line entry here so the survey picks it up. Keep
entries to a single descriptive line; the detail belongs in the linked file. A doc that isn't linked
here is a doc that won't be read.
