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
detects and reports on the env snapshot as a warning issue naming them plus `cleanup_pending` — for
the operator to clean up, never auto-deleted (removal is only via the bodyless bulk
`POST /environments/{envId}/repos/cleanup` action, which removes every copy currently reported):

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
`home/<dir>` (one hostPath dir per overlay — the system list `.cache .vscode-cli-servers
.vscode-server .vscode-remote-containers .vscode-cli-data` unioned with the manifest's `homeOverlays`
and every selected toolchain's `homeOverlays`, D115), and each catalog service's data lives under
`sidecars/<subfolder>`. The **shared**
tier is the one `<zfs>/system/home`, and the **per-pod** tier — the `.local` ImageVolume; no home
overlay is a per-pod `emptyDir` any more (`HOME_OVERLAY_DIRS` is empty) — has no env-folder counterpart.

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

The **shared home** `<zfs>/system/home` gets the same reconciling treatment for the same
`DirectoryOrCreate`-race reason, but **top-directory-only**: `ensure_system_home` chowns just the
directory to the home uid on every bring-up (`_chown_to_home_uid`, non-recursive — contrast the
create-once overlay/sidecar chowns and the recursive `state/` reconcile). Its hostPath mount is
`DirectoryOrCreate` too, so a pod can create it `root:root` ahead of the controller; a create-once
chown never repairs that, and the env — running as the home uid — then can't create files in the
root-owned 755 dir, so the first env's setup can't write into the home and the env never reaches
running (#302). The chown stops at the directory: it must **not** recurse into the operator-seeded
content the home holds (the claude.ai credential, `~/.claude.json`, the tunnel login, dotfiles,
shell history), which a recursive chown would re-own. A non-root controller (the tests) logs the
failure instead of raising.

A failed `state/` or `work/` chown (`_chown_state_tree` / `chown_env_work`) also **signals** back to
the bring-up — each returns whether it succeeded, relayed for `state/` through `ensure_env`'s return —
so `_bring_up` appends a stored **`warning`** to the env's startup-issues list naming the Start/Reset
remedy that re-runs the chown (slice 110 T3). The pod comes up Ready, so by the D165 demarcation it is
a **warning**, not an error; the prose carries the weight. It is an append to the existing list (no
`metadata.json` shape change), so it rides the same clear lifecycle as 099's compose degrades: cleared
by the next attempt, kept through a successful one.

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
`op`, `opSetAt`, the startup-issues list `issues`, and the pod-alive marker `podAliveAt`. The env's
*shape* is **not** stored here — it is read from the on-disk manifest every reconstitution (D045).
Three fields are load-bearing beyond identity:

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
- **`issues`** — the **startup-issues list** (below).
- **`podAliveAt`** — the **pod-alive marker** (below).

### The startup-issues list (`issues`, slice 103, D165)

> **What the env's last bring-up attempt has to say about itself.**

A list of `EnvIssue` entries — the same model the wire's `Environment.issues` uses, reused for
storage rather than forked into a second, storage-shaped one. Each entry is pure prose: a
`severity` (`error` | `warning`), a `title`, an optional `detail` and an optional `time`. An
`error` is a failure the attempt could not continue past; a `warning` is a problem it carried on
past. With no live pod to read a Failed phase from, a recorded **`error`** is what makes status
derive `error` and the env be retained for inspection.

**The store exposes three primitives, one per clear rule** (`MetadataStore`), all under the env
lock like every other mutator:

| Primitive | What it does |
|---|---|
| `append_issue` | appends one entry of **either** severity — never an overwrite |
| `clear_issues` | drops **every** entry |
| `clear_error_issues` | drops only the `error`-severity entries; **warnings survive** |

**The list describes one attempt, and three rules keep it that way**
(`EnvironmentService`; `/reset` clears explicitly and independently):

1. **Cleared synchronously at the entry point** — `/start` and `/reset`, so the previous attempt's
   entries drop the moment the operator acts rather than when the build works. It runs *after*
   `check_admission`, so a **refused** admission leaves the recorded failure intact — the upgrade
   roll depends on that.
2. **Cleared again at the top of an attempt's own execution** — `_bring_up` *and* `_teardown`
   alike. Rule 1 fires before the attempt is even queued, and the job slot is acquired on the
   *worker* thread, so there is an unbounded **queued window** in which an out-of-band recorder can
   append (the stuck detector explicitly can; the departure detector's epoch guard confines its
   write to exactly this window). Without this, such an entry outlives the attempt that disproved
   it and latches a permanent `error` on an env that came up healthy.

   **The teardown half is load-bearing, not symmetry for its own sake.** A teardown that cannot
   finish (a pod wedged `Terminating`, R-003) is re-submitted by the recovery pass's delete-resume
   **every tick, indefinitely** — and an `op=delete` env can reach no other clear: `/start` refuses
   it (409) before its clear, `/reset` refuses anything not `stopped`, and stop/kill only record an
   op. It is the one production path that retries its own append, so without this clear the record
   would grow by one identical entry a minute, durably, with no operator action able to prune it.

   **What it trades, stated because a consumer will meet it.** A **`deleting`** env's list is
   therefore empty for as long as its teardown is executing — which for a wedged pod is however long
   `wait_for_pod_gone` blocks. An env that arrived carrying a bring-up error and is then Deleted
   shows no `status_reason` for that window, where before the teardown clear existed it showed the
   bring-up error's detail. No durable end state changes: a teardown that fails re-records within the
   same run (leaving exactly its own entry, which is what the pre-slice overwrite left too), and one
   that succeeds removes the env. `stopping` / `stopped` are **not** affected — stop and kill only
   record an op — so the manual's Kill promise is untouched. Read *"only a new attempt or `/reset`
   clears the list"* with a teardown counted among the attempts.
3. **On success, only the `error` entries are cleared.** A successful attempt proves no error is
   current — a fatal problem fails the attempt, so an error still standing at success is a stale
   out-of-band one. It closes the window rule 2 cannot: the recovery pass decides and then writes
   with no lock and no re-check, so a bring-up picked up in that gap runs rule 2's clear and *then*
   takes recovery's append. **The severity scoping is a decision, not an oversight**: a warning is
   recorded by an attempt that goes on to succeed, and that is exactly when the operator must still
   be told. Tidying it into an unconditional clear leaves a green env with no record of what was
   dropped.

An abort at one of the bring-up's safe points does neither: it leaves what the attempt appended
standing. A supersede says the operator changed their mind, not that the entry was wrong, and the
env is heading for `stopped`/`deleting` — where the entry **cannot hold the env in `error`**
(`derive_status` answers from the op *before* it reads `errored`) but is **still read**: the
`status_reason` rider surfaces the newest error's detail at every status, `stopped` and `deleting`
included. That is deliberate and is the promise [the manual makes about
Kill](../../../manual/docs/behavior/lifecycle.md) — a killed environment reads `stopped` and *keeps
the explanation on its card*. So the abort leaves an entry that explains the env without holding it
anywhere; the next attempt clears it.

**No dedup and no cap.** The existing no-error gates already deliver one-incident-one-message, and
rule 2 bounds growth *because every async attempt — bring-up and teardown — clears first*, so a cap
would trade a real behaviour (keeping every failure of the current attempt) for a hypothetical one.
That reasoning is only as good as the clear it rests on: an append on a path with no attempt behind
it, and so no clear, would have no bound at all, which is exactly why the teardown clear exists.

**Every gate reads `has_error`, never "the list is non-empty."** Nine sites ask *"has this env
recorded a failure"* — the status projection, the curated `status_reason` rider, the stuck
detector, the departure gates, the roll's three, and the on-success clear's own read gate. They all
resolve through one predicate on the record (`EnvMetadata.has_error` — an `error`-severity entry
exists). Answering "the list is non-empty" instead would silently change all nine at once: an env
carrying only a warning would derive `error`, lose its curated bring-up rider, and stop being
flagged when genuinely stuck. `status_reason` resolves through `EnvMetadata.latest_error` — the
**most recently appended** error, so the newest failure explains the env exactly as it did when
recording an error was an overwrite.

#### Migration: convert on read

This replaced a single stored `lastError` object, so it is a change to a **persisted shape** — an
external surface under [change-discipline](../../../docs/conventions/change-discipline.md), which
requires the change to account for what already exists live. **The mechanism is convert-on-read**: a
record carrying the legacy `lastError` yields a one-element `issues` list with `severity: error`,
carrying its `title`, `detail` and `time`. The legacy `type` (a `ProblemType`) has no counterpart on
`EnvIssue` and is dropped, which loses nothing — only `validation_error` and `internal` ever reached
it.

It is **not optional**, and the reason is a quirk of this model: `EnvMetadata` is `extra="ignore"`
(a deliberate divergence from `CamelModel`'s `extra="forbid"`), so without a conversion the legacy
key is dropped *silently*, `issues` defaults to `[]`, and an env sitting in `error` across the
deploy quietly derives a non-error status with its explanation gone. That same `extra="ignore"` is
why the conversion runs in a `before`-mode validator on the raw record: by the time an `after`
validator runs the key is already gone. (The record carries no schema/version marker, so presence of
`lastError` is the only available discriminator.)

**It is self-retiring.** Every mutator rewrites the whole record, so the first write after the
deploy erases the legacy key permanently — this is a *"reconcile that tolerates the old shape until
re-created"* in the discipline doc's sense, not the standing dual-shape adapter that doc forbids.
Note this is the **other** route that doc allows than the one the nesting change above took (a
one-time manual delete, no migration code): a stray flat folder was inert and invisible, whereas a
dropped `lastError` would silently change an env's status, so it is worth conversion code that
deletes itself.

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

**`set_op` clears it, and nothing else does** (`append_issue`/`clear_issues`/`clear_error_issues`/
`set_name` all preserve it).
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

Every mutator (`set_op`, `append_issue`, `clear_issues`, `clear_error_issues`, `set_name`) is a
**read-modify-write** —
`read()` → `model_copy(update=…)` → atomic write — and `model_copy` carries the writer's *whole*
snapshot of the record. The atomic write makes each **write** atomic; it does **not** serialise the
**pair**, so two interleaved mutators lose an update. That matters because several threads mutate
this store concurrently: the **API thread** (`set_op` on stop/kill/start/reset/delete, `clear_issues`
on **start and reset only** — **`stop` and `kill` never touch the stored issues at all**, which is
what the upgrade roll depends on; `delete` likewise records only an op *on this thread*, but its
**async teardown** clears the list when it runs, per rule 2 above; `set_name` on a rename), the
**bring-up/teardown pool threads**
(`clear_issues` at the top of an attempt, `append_issue` on a failed step, `clear_error_issues` on
a successful bring-up), the **recovery thread** (`append_issue`) and the **watch thread**
(the pod-alive marker, see [recovery.md](../lifecycle/recovery.md)). An `append_issue` that read before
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
