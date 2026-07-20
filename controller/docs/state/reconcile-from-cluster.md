# Reconcile from the cluster — no database

The controller has **no database** (D019/D046). An `Environment` is reconstructed on every read from
the durable + live sources; nothing about an env is stored in a second place that could drift. The
system-wide framing is in [no-database](../../../docs/conventions/no-database.md); this doc is the
controller mechanics.

## The four sources

`EnvironmentStore` (`store.py`) gathers, per env:

1. **`metadata.json`** on ZFS → identity (`envId`/`repo`), `createdAt`, and the desired-op marker
   (`create|start|stop|delete`) — the only controller-managed lifecycle state (see
   [storage-and-metadata.md](storage-and-metadata.md)).
2. the on-disk **`.kubecoder/config.yaml`** manifest in the primary checkout → the env's *shape*
   (profile, services, ports, ref). Read **fresh every time** (D045), so an ad-hoc edit takes effect
   on the next read.
3. the live **pod/service** from the watch cache (`live.py`) → phase/ready/node, LB IP/DNS (see
   [watch.md](watch.md)).
4. the worker's **`GET /status`** (surface ③), held in an in-memory cache (`live.py`) keyed by env-id
   → Claude session + tunnel + setup state. The controller no longer reads a worker status file off
   ZFS; it **pulls** `/status` into the cache (populated on the SSE path — see
   [notifications.md](../surfaces/notifications.md)) and reads it synchronously here, exactly like the
   pod/service cache. The worker still never dials out (D002); this detail is projected from
   cache-entry **presence**, so a stopped/unreachable env (no entry) carries none of it (see
   [status-derivation.md](status-derivation.md)).

`EnvironmentBuilder.build` is a pure function of these inputs; the store just gathers them. `status`
itself is a pure derivation (see [status-derivation.md](status-derivation.md)), so a restart or a
missed/duplicate watch event always re-derives the same value — there is no stored status to drift.

## The manifest's catalog-backed names are resolved, not trusted

Source 2 is authored outside the controller, and since slice 099 a `profile` or `services` entry
naming no catalog entry no longer refuses the environment: `degrade_catalog_names` substitutes
`config.default_profile` or drops the entry, records a `warning`, and composition continues
(`podcomposer.py`; see [admission.md](../lifecycle/admission.md)). So the projection meets manifests
whose names resolve to nothing, and it resolves them **the same way composition did**:

- `profile` → `_composed_profile_name`: the authored name if `config.profiles` holds it, otherwise
  `default_profile`. Absent and empty are the same case as unknown — all three land on the default,
  matching `ControllerConfig.profile`'s `name or default_profile`. `memory_limit` and the tunnel's
  `autoStart` default then come from **that** profile, so `/capacity` sums the limit the pod actually
  reserves.
- each `services` entry → `_build_services` skips one `config.services` does not hold.

**The projection re-derives nothing else.** It produces no warning of its own and never reads the
catalog Secret; the entries naming what was substituted or dropped were written at compose time and
are projected from `EnvMetadata.issues` as recorded. This split is the ruling in 099's `qa_log.md`
(Q8): the decision is recorded where it is made, and the read path only has to agree with it. A card
that named the requested-but-unknown profile, or listed a dropped service as ready on its exposed
port, would contradict the warning printed beside it.

The usual read-model caveat still applies and is not special to degrading: the manifest is read fresh
while the pod was composed earlier, so an edit — to `config.yaml` or to the controller catalog — moves
the card before it moves the pod. That gap is what the restart fingerprint reports (see
[sync.md](../lifecycle/sync.md)).

## env-id is the join key

Every controller-created object carries the two managed labels — `app.kubernetes.io/managed-by:
kubecoder` and `homelab.local/env-id: <env-id>` (`constants.env_labels`). The watch and all
reconstruction select on `MANAGED_SELECTOR`; per-env object names are derived from the env-id
(`naming.py`), which is `<slug>-<6 hex>` (the slug from `owner/Name`, the hex for uniqueness), itself
DNS-label-safe so it also forms the `<env-id>.home` host. **A new per-env object must carry these two
labels or it becomes invisible to the controller.** The one exception is the HTTPS-offload front
Service, which carries a third marker label and is deliberately filtered out of the env's main-Service
slot — see [https-offload.md](../kubernetes/https-offload.md) and [watch.md](watch.md).
