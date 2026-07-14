# Storage layout & metadata

The env's folder on the mounted ZFS share is the durable home for the small amount of state that
can't be derived from live Kubernetes objects (D046). The shared-home storage model is
system-level ([shared-home](../../../docs/platform/shared-home.md)); this doc is the controller's
on-share layout and the `metadata.json` record.

## The pool layout

The controller mounts the share at `storage.zfsMountPath` (e.g. `/zfs`) and owns the tree
(`storage.py`, `config.py`, `layout.py`). The pool root holds one **per-project `<slug>/` dir** for
every project that has an env (plus `system/`), each nesting env-**unique** `envs/<hash>/` folders
and env-**shared** `repos/<repo-slug>/` clones (D122):

```
<zfs>/<slug>/envs/<hash>/metadata.json
<zfs>/<slug>/envs/<hash>/work/...        # the repo checkouts (the manifest lives in the primary repo)
<zfs>/<slug>/envs/<hash>/home/<dir>/...  # one dir per per-env persistent home overlay (D096)
<zfs>/<slug>/envs/<hash>/sidecars/<subfolder>/...   # each catalog service's persistent data (D096)
<zfs>/<slug>/envs/<hash>/state/...       # the worker daemon's private per-env state (D099)
<zfs>/<slug>/repos/<repo-slug>/...       # one shared clone per shared-repo URL (D122)
<zfs>/system/home                        # the one shared home, mounted on every env pod
<zfs>/system/recents.json                # the repo MRU
```

`<slug>, <hash>` is exactly `naming.split_env_id(env_id)` — the slug half of the env-id (which scopes
the project) and its random `<6hex>` suffix. **The env-id is unchanged**: it is still the Kubernetes
object / label / DNS name; only the on-disk path nests (so any pre-existing flat `<env-id>/` folder
from an earlier live test is orphaned by the new derivation — a one-time **manual** delete, no
migration code, and it is inert in the meantime since it has no `envs/` child). The single
`<slug>/envs/<hash>` derivation lives once in `layout.py` and is reused at every path site (storage,
metadata, the pod hostPaths, the read-model `env_folder`), so the dirs the controller provisions and
the dirs the pod mounts cannot drift.

`envs/<hash>/state/` is the worker daemon's **private** per-env state (D099): the controller provisions,
chowns, and lifecycle-manages it and hostPath-mounts it into the dev container at
`/var/lib/kubecoder-worker`, but **never reads or writes its contents** — the worker is the sole
reader/writer (its session registry `runtime-state.json` lives there). Everything system-wide lives
under `<zfs>/system/`, and the amended pool-root invariant is that the root holds per-project `<slug>/`
dirs plus `system/` (D061/D122).

## Shared project repos (D122)

A manifest extra-repo marked `shared: true` is cloned **once** into `<slug>/repos/<repo-slug>` — a
sibling of the project's `envs/`, **not** inside any env's `work/` — and hostPath-mounted into every
env of the project (see [pod-composition](../kubernetes/pod-composition.md)), so the project's
environments share one working tree. The clone folder is deduplicated by a slug derived from the repo
URL (`gitclient.repo_slug` — GitHub-HTTPS-only, `owner/Name` → `slugify`), so the same URL referenced
by multiple envs (regardless of each env's chosen mount `path`) resolves to one folder; an
unparseable URL or an unsafe/duplicate slug is rejected at admission (`ManifestInvalid`). Clone-if-
absent holds (D045): a present shared checkout is never pulled/fetched/reset. Because a shared clone
lives outside every env folder, a **reset** (wipes only `envs/<hash>/work/`) and a **delete** (removes
only `envs/<hash>/`, never the `<slug>/` parent or its `repos/`) leave it intact by construction. A
shared clone is created with `gc.auto=0` (so in-pod git never auto-GCs it under concurrent multi-env
access) and the controller runs a **weekly, due-based** `git gc` against it from a per-clone last-GC
marker (`shared_repo_gc.py`; see [recovery](../lifecycle/recovery.md) for the daemon-loop shape).

The shared-repo model can leave two kinds of **dead-weight copy** on disk, which the controller
detects and reports on the env snapshot (`dead_weight_copies`) for the operator to clean up — never
auto-deleted (removal is only via the `POST /environments/{envId}/repos/cleanup` action):

- **shadowed** (per-env): a leftover checkout at `envs/<hash>/work/<path>` for a repo the env now
  marks shared (hidden under the `/work/<path>` overmount in the running pod).
- **orphaned** (project-wide): a shared clone at `repos/<repo-slug>` that **no** env of the project
  marks shared. Detection is project-wide and **fails safe** — the project's shared-repo union is
  computed once per request, and if any env's manifest is transiently unreadable (e.g. a sibling
  mid-reset, whose `work/` is wiped) the union is marked incomplete and **all** orphaned detection +
  deletion is suppressed for the project, so a clone another env still shares is never reported
  orphaned nor deletable (it self-heals when the manifest is readable again).

The env folder carries the durable counterparts of the three home tiers
([shared-home](../../../docs/platform/shared-home.md)): the **per-env persistent** overlays back
`home/<dir>` (one hostPath dir per overlay — the system list `.cache .npm .vscode-cli-servers
.vscode-server .vscode-remote-containers` unioned with the manifest's `homeOverlays`), and each catalog
service's data lives under `sidecars/<subfolder>`. The **shared** tier is the one `<zfs>/system/home`,
and the **per-pod ephemeral** tier (`.npm-global`, `.vscode-cli-data`) is an `emptyDir` with no on-share
backing.

`StorageManager.ensure_env(env_id, persistent_overlay_dirs, service_subfolders)` creates the env tree
(idempotent, never touching an existing checkout): `work/`, one `home/<dir>` per persistent overlay,
one `sidecars/<subfolder>` per service, and `state/` (the worker-private dir, D099). It **chowns only
a freshly-created** overlay/sidecar dir to the home uid (an already-present dir — and its
content/ownership — is left untouched, so a service that re-owned its data dir survives a restart and
a persistent overlay's contents persist, CT-07).

`state/` is the deliberate exception: its **ownership is reconciled on every bring-up** — create,
start *and* reset — by a recursive chown to the home uid (`_chown_state_tree`, modelled on
`chown_env_work`; only the ownership, never the contents, so a restart still preserves the worker's
sessions). The dir gets created root-owned behind the controller's back — the pod's hostPath mount is
`DirectoryOrCreate`, so the kubelet creates it as root if it wins the race, and `reset_state` recreates
it as the root-running controller — and the worker runs as the home uid, so under the old create-once
chown a root-owned `state/` made the worker's registry write fail EACCES and `kc session create` 500
forever, with neither `/start` nor `/reset` healing it (prd, 2026-07-12; slice 080). A non-root
controller (the tests) logs the chown failure instead of raising.

The manager also chowns the work tree to the home uid after the root-running controller clones into it
(`chown_env_work`, run at the end of each bring-up — see
[provisioning.md](../lifecycle/provisioning.md)). On a **reset** it wipes
`work/` **and** `state/` (`reset_work` + `reset_state` — a fresh start has no sessions to restore;
`metadata.json`, `home/`, and `sidecars/` all survive, D090/D096); a **restart** (stop→start)
preserves `state/` so the worker can restore its sessions (D069); and a **delete** removes only the
env's `envs/<hash>/` folder (`remove_env`) — never the `<slug>/` parent, its `repos/` clones, or a
sibling env, and the shared home is never touched. An `rm` that empties the last env of a project
leaves an empty `<slug>/` shell in place (it is not garbage-collected).

## Enumerating envs under the nested layout

`metadata.json` now sits two levels down, so `MetadataStore.list_env_ids()` walks each non-`system`
pool-root `<slug>/` dir that has an `envs/` child and yields `<slug>-<hash>` for every
`envs/<hash>/metadata.json` — skipping `system/`, a `<slug>/` with only `repos/` (no `envs/`), and the
`repos/` sibling, so a project resource is never mistaken for an env. The recovery orphan sweep
(`orphan_env_dirs` + `_sweep_orphans`, see [recovery](../lifecycle/recovery.md)) is reworked for the
nesting: it reaps only a metadata-less `envs/<hash>/` remnant (reconstructing the env-id from the
nested path via `layout.env_id_from_env_path`, since the leaf name alone is just `<hash>`), and never
a `<slug>/` parent or a `repos/` sibling.

## metadata.json

`EnvMetadata` (`metadata.py`) is the durable per-env record: `envId`, `repo`, `createdAt`, the desired
`op`, `opSetAt`, a recorded `lastError`, and the pod-alive marker `podAliveAt`. The env's *shape* is
**not** stored here — it is read from the on-disk manifest every reconstitution (D045). Three fields
are load-bearing beyond identity:

- **`opSetAt`** — when the current `op` was last recorded. Stamped on create and refreshed on every
  `set_op`, so a legitimate `/start` resets the grace window the recovery pass measures against (see
  [recovery.md](../lifecycle/recovery.md)). `createdAt` is set once and is the wrong anchor for a
  long-lived env that is later started. It is also what makes `(op, opSetAt)` the **identity of an op
  instance** (`EnvMetadata.op_instance`) — *which recording* of `start` this env is running, not merely
  that it is running one. **Both** slice-082 writers depend on it: each decides outside the store lock
  (their decision includes a k8s confirming read, which the lock is never held across) and writes
  inside it, re-validating against the instance it decided from — so the pod-alive stamp (below) never
  records evidence about a superseded bring-up's pod, and the departure detector never records a "your
  pod was evicted" verdict about a pod the operator has already Retried past (see
  [recovery.md](../lifecycle/recovery.md)). The op's *value* cannot serve: `/stop` → `/start` returns
  it to `start`, so only the instance distinguishes one recording from the next.
- **`lastError`** — set when an async bring-up/teardown fails (there is no pod to read a Failed phase
  from), so status derives `error` and the env is retained; cleared on a retry.
- **`podAliveAt`** — the **pod-alive marker** (below).

### The pod-alive marker (`podAliveAt`, slice 082)

> **Under the current `op`, the controller has observed this env's pod *alive*.**

Live pod state exists only in the in-memory `LiveCache`, so a controller restart erases it — and an
env whose pod was evicted then looks exactly like a bring-up that never had a pod. `podAliveAt` is
that one fact, made **durable**. Absent (`null` / the field missing, as on every pre-082
`metadata.json`) means *no pod has been observed alive under the current op* — so a pod-less env is
not, by itself, evidence that anything departed.

**Alive** is decided by the single predicate `live.pod_liveness` (`live.py`, alongside the pod
extraction and the `FAILED_PHASES` set `status.py` derives `error` from — one home, no second copy):
the pod object is **present**, carries **no deletion timestamp**, and is **not in a failed phase**.
`Pending` and `Running` both count, ready or not — a pod evicted before it ever went Ready still
existed.

It is stamped by `PodAliveObserver` (`pod_alive.py`) from **two observation points**: the watch's
composed change hook (ahead of the event reconciler, in both composition roots) and the recovery
pass, whose startup kick runs *after* the watch has warmed the cache and so **backfills** every
already-running env — including envs that were running long before this field existed (a controller
deploy does not restart env pods). It is evidence of *observation*, not of creation: no bring-up need
have run in this process.

**The cache is the trigger; an authoritative read is the evidence.** The `LiveCache` is written only
by the pods watch thread, so it is routinely stale in exactly the window that matters: between a
`delete_pod` returning and that pod's terminating `MODIFIED` being delivered (an ordinary scheduling
delay — or an unbounded stream-reconnect gap), it still holds the **pre-deletion** snapshot of a pod
that is already dying. The hook, meanwhile, fires on *any* pod **or service** event and on every
resync replay — and a bring-up's own `create_service` replace fires one squarely inside that window.
A stamp taken from the cache alone would therefore record "alive" for the very pod a `/stop` just
deleted, re-opening the `/stop` → `/start` false positive the marker exists to prevent. So the stamp
**confirms against the apiserver** before it writes: one `get_pod`, normalised through the watch's
own `live_pod_from_obj` extraction and classified by the same one predicate. A failed or timed-out
confirmation simply does not stamp (never latch on an unknown); the next hook entry retries.

The **two exclusions are load-bearing** — they are what make the marker's suppression structural:

- a **terminating** pod never stamps. After `/stop` → `/start` (the routine restart — `start()`
  proceeds on a `stopping` env), `set_op(start)` has cleared the marker while the *old* pod is still
  Terminating. If the dying pod could re-stamp it, a departure detector would latch a false error on
  every restart.
- a **failed** pod never stamps. On a Retry against an evicted corpse, `set_op(start)` clears the
  marker while the corpse is still present. If the corpse could stamp it, the [failed-pod
  recorder](../lifecycle/recovery.md) would re-fire during the operator's own Retry — which is the
  Retry that actually happens.

**`set_op` clears it, and nothing else does** (`set_error`/`clear_error`/`set_name` all preserve it).
That is what makes every commanded pod removal quiet: stop, kill, delete and the compensating delete
all record their op **before** touching the pod, so the marker is already gone when the pod goes. A
create writes a brand-new record (`new_metadata`), unstamped by construction.

**The evidence is bound to the op *instance* it was gathered under.** The confirming read takes time,
and the record is mutable while it is in flight: the full-sync restart (`set_op(stop)` → `delete_pod`
→ `set_op(start)`) can run to completion during that round trip, and it holds **no job slot**, so
nothing else suppresses it. Because it returns `op` to the *value* `start`, an in-lock check that only
asked "is this still a bring-up op?" would happily write the **old** pod's evidence under the **new**
start — the marker would then claim a pod that no longer exists, and the departure detector would page
the operator on a healthy restart. So the stamp captures the op instance — `(op, opSetAt)` — *before*
the read, and writes only if the record is still that same instance. Atomic on the op's **identity**,
not merely its value.

The write half is therefore a read-check-write **inside** the store's per-env lock (the `locked(env_id)`
seam below): re-read, check the instance is unchanged and the marker still absent, write. A `set_op`
racing it either lands first (the stamp sees a new instance and declines) or waits (and then clears
the marker the stamp just wrote) — the record can never carry another op's evidence. (The apiserver
read is taken *outside* the lock: the lock is held across the store's own file IO and nothing else —
the lock-ordering rule in [gate.md](../lifecycle/gate.md) — which is precisely why the instance check
has to exist.)

**Writes — and confirming reads — are transitions, not events.** The gates run cheapest-first: the
cache check is free; the record read then short-circuits any **already-stamped** env, so it never
reaches the apiserver again; only an env that is unstamped *and* looks alive confirms — essentially
once per bring-up, when its new pod comes up. Steady state is one record read per hook entry (the
same order as the reconcile the hook already runs), zero writes, and zero k8s reads. That read is the
**first synchronous network IO on the watch thread** — bounded by the imperative client's 30 s
deadline, and an apiserver slower than that has already broken the watch itself (which the crash-only
watchdog polices, see [watch.md](watch.md)). A slow read cannot produce a *wrong* stamp: the
op-instance check turns lateness into a declined stamp, retried on the next hook entry.

Writes are **atomic** (tmp file + rename) so a concurrent read never sees a partial file. The repo
**recents MRU** (`<zfs>/system/recents.json`) is maintained here too — deduped, capped at 10, pushed
on each create — feeding [repo-discovery.md](../config/repo-discovery.md).

## Mutations are serialised per env

Every mutator (`set_op`, `set_error`, `clear_error`, `set_name`) is a **read-modify-write** —
`read()` → `model_copy(update=…)` → atomic write — and `model_copy` carries the writer's *whole*
snapshot of the record. The atomic write makes each **write** atomic; it does **not** serialise the
**pair**, so two interleaved mutators lose an update. That matters because several threads mutate
this store concurrently: the **API thread** (`set_op`/`clear_error` on stop/kill/start/reset/delete,
`set_name` on a rename), the **bring-up pool threads** (`set_error` on a failed bring-up,
`clear_error` on a successful one), the **recovery thread** (`set_error`) and the **watch thread**
(the pod-alive marker, see [recovery.md](../lifecycle/recovery.md)). A `set_error` that read before
a concurrent `set_op(stop)` landed would write the old op straight back — the env would never derive
`stopped`, and a lost `set_op(delete)` would defeat the recovery pass's delete-resume.

So each read-modify-write is held under the **env's own lock** (`MetadataStore.locked` — an
`EnvGate`-style registry: the registry lock guards only find-or-create, never the work), making it
one indivisible unit against that record. The lock is **per env**, so one env's file IO never
serialises another's; it is **re-entrant**, because the mutators write through the public `write()`,
which takes the same lock (a blind create-path write has to serialise against a concurrent mutator
too); and it is held across the store's own file IO and nothing else — never a k8s call, a
reconcile, or an event emit (the lock-ordering rule in [gate.md](../lifecycle/gate.md)). A new
in-lock mutation whose check must happen *inside* the serialisation (read → check → write, as the
marker stamp does) composes through the same `locked(env_id)` seam. The recents MRU is a
read-modify-write on **one shared file**, so it has its own single lock.

**Reads stay lock-free**, deliberately: the tmp+rename write already guarantees a reader sees a
complete file, and `EventReconciler.reconcile` reads the record *while holding its own lock*, so
locking the read path would introduce a reconciler-lock → store-lock ordering edge (latent today —
no store mutator reconciles — but it is why reads must not casually take the lock).

The scope is **in-process**, which is the right scope: the controller is a single replica whose
other coordination (the `LiveCache`, the `EnvGate`) is in-memory too, so an in-process lock covers
every writer. A second replica would need file locking on the share — noted, not built.
