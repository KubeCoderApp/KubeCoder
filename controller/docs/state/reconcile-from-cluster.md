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

## env-id is the join key

Every controller-created object carries the two managed labels — `app.kubernetes.io/managed-by:
kubecoder` and `homelab.local/env-id: <env-id>` (`constants.env_labels`). The watch and all
reconstruction select on `MANAGED_SELECTOR`; per-env object names are derived from the env-id
(`naming.py`), which is `<slug>-<6 hex>` (the slug from `owner/Name`, the hex for uniqueness), itself
DNS-label-safe so it also forms the `<env-id>.home` host. **A new per-env object must carry these two
labels or it becomes invisible to the controller.** The one exception is the HTTPS-offload front
Service, which carries a third marker label and is deliberately filtered out of the env's main-Service
slot — see [https-offload.md](../kubernetes/https-offload.md) and [watch.md](watch.md).
