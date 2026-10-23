# The per-env `metadata.json` record

`EnvMetadata` (`metadata.py`) is the durable per-env record: the small amount of state that cannot be
derived from live Kubernetes objects (D046), persisted as `metadata.json` in the env's folder. The
folder it sits in is [storage-and-metadata.md](storage-and-metadata.md); the projection that reads it
is [reconcile-from-cluster.md](reconcile-from-cluster.md).

The env's *shape* is deliberately **not** stored here. Profile, services, ports, ref and the declared
repos are read from the on-disk manifest on every reconstitution (D045), so the record never has to
be kept in step with a file the operator edits.

## The fields

| Field | What it carries |
|---|---|
| `envId`, `repo` | identity — the env-id and the `owner/Name` it was created from |
| `createdAt` | set once at create and never re-stamped |
| `op` | the desired lifecycle operation: `create` \| `start` \| `stop` \| `delete` |
| `opSetAt` | when the current `op` was recorded (below) |
| `name` | the optional display name, given at create or set by a rename; `None` falls back to the env-id everywhere |
| `managedBy` | the client that manages the env, set once at create and never changed; `None` for none — [operations.md](../lifecycle/operations.md#the-managing-client-d296) |
| `issues` | the persisted issue list — [issues-channel.md](issues-channel.md) |
| `podAliveAt` | the pod-alive marker — [pod-alive-marker.md](pod-alive-marker.md) |
| `restartsAtLastReady` | the last-Ready restart watermark — [ready-watermark.md](ready-watermark.md) |
| `quarantinedAt` | the repair's stand-in marker — [metadata-repair.md](metadata-repair.md) |
| `mode`, `recoveryRefusal` | the env's declared `normal`/`recovery` mode and the refusal behind it — [recovery-mode.md](../lifecycle/recovery-mode.md) |
| `lastEnvActivity` | the newest real use the controller has learned of, forward only — [below](#the-last-activity) |

`op` and `restartsAtLastReady`, plus the live pod, are the whole input to
[status derivation](status-derivation.md); the record stores no status of its own.

The model is `extra="ignore"`, a deliberate divergence from the contracts' `extra="forbid"`: a key the
model does not declare is dropped rather than raising, so a record the controller did not write the
whole of still loads. Two read-time normalizations ride on that. A record with no `opSetAt` reads back
with `createdAt` in its place, so the field is always populated for the readers below; and a record
carrying a flat `lastError` key reads back as a one-element `issues` list — which
[issues-channel.md](issues-channel.md) covers, because dropping that key in silence would cost an env
its explanation.

## `opSetAt` makes an op *instance*

`opSetAt` is refreshed on every `set_op`, so a legitimate `/start` resets the grace window the
stuck-env pass measures against ([stuck-env.md](../lifecycle/stuck-env.md)). `createdAt` cannot serve:
it is set once, so it is the wrong anchor for a long-lived env that is later started.

The pair `(op, opSetAt)` is `EnvMetadata.op_instance` — **which recording** of `start` this env is
running, not merely that it is running one. The op's *value* cannot distinguish them: a `/stop` →
`/start` returns it to `start`. `set_op` is the sole writer of both halves and writes the file under
the env lock before returning, so two successive recordings can never share a timestamp.

The instance exists because three writers decide **outside** the store lock and write **inside** it —
each takes a confirming apiserver read, which the lock is never held across. All three re-validate
against the instance they decided from, so evidence gathered under one op can never land under
another: the [pod-alive stamp](pod-alive-marker.md) never records a superseded bring-up's pod, the
[last-Ready watermark](ready-watermark.md) never lands an outgoing pod's position on top of the
incoming pod's own, and the [departure detector](../lifecycle/departure.md) never records a "your pod
was evicted" verdict about a pod the operator has already retried past.

## Writes are atomic

Every write goes to a temporary file beside the record and is renamed into place, so a concurrent
reader always sees a complete file — which is what lets reads stay lock-free.

The temp name is a **fixed** `.tmp` sibling rather than a unique one per writer, and that is safe
because writers of one path are already serialised: the three writes of a record (`write`, the
mutators' write half, and the [repair's reseed](metadata-repair.md)) all run under that env's lock,
and `recents.json` — the only other user of the same helper — runs under the recents lock. Two
in-process writers can never share the temp path, and the store declares cross-process writers out
of scope.

## Mutations are serialised per env

Every mutator — `set_op`, `append_issue`, `clear_issues`, `clear_error_issues`, `set_mode`,
`set_name`, `record_activity` — is a **read-modify-write**: `read()` → `model_copy(update=…)` →
atomic write, where `model_copy` carries the writer's *whole* snapshot of the record. The atomic
write makes each **write** atomic; it does not serialise the **pair**, so two interleaved mutators
lose an update. Five kinds of thread mutate
this store concurrently — the API thread, the bring-up/teardown pool threads, the stuck-env thread,
the watch thread and the worker threads the notification subscribers hop to — and the losses are not
cosmetic: an
`append_issue` that read before a concurrent `set_op(stop)` landed writes the old op straight back, and the env then never derives `stopped`; a
lost `set_op(delete)` defeats the stuck-env pass's delete-resume.

So each read-modify-write is held under the **env's own lock** (`MetadataStore.locked`), making it one
indivisible unit against that record:

- **Per env**, through an `EnvGate`-style registry whose own lock guards only find-or-create, never
  the work — so one env's file IO never serialises another's.
- **Re-entrant**, because the mutators write through the public `write()`, which takes the same lock:
  a blind create-path write has to serialise against a concurrent mutator too.
- Held across **the store's own file IO and nothing else** — never a k8s call and never a reconcile
  (the lock-ordering rule in [gate.md](../lifecycle/gate.md)). The one thing that may be *read*
  under it is a leaf in-memory query that takes no further lock and does no IO. The one *publish*
  that runs under it is the [repair's](metadata-repair.md): every mutator takes its read inside its
  own hold, so a repair reached from there publishes with the env lock still held, which is safe only
  because that listener reconciles nothing and takes no reconciler lock.
- The seam a new in-lock mutation composes through: a check that must happen *inside* the
  serialisation writes `with store.locked(env_id): …`, as the pod-alive stamp does.

**Reads stay lock-free**, and the reason is structural rather than performance. `ChangeReconciler`
takes its whole derive *while holding its own lock*, so locking the read path would put every
reconcile behind this one and turn the reconciler-lock → store-lock ordering edge into the standing
shape rather than a single branch. The [repair](metadata-repair.md) is the one read that takes that
edge, knowingly; it stays acyclic because the edge runs one way only — no holder of this lock
reconciles, and no mutator here calls into the reconciler
([change-reconciler.md](../surfaces/change-reconciler.md)). Keep the happy path lock-free.

The scope is **in-process**, which is the right scope: the controller is a single replica whose other
coordination (the `LiveCache`, the `EnvGate`) is in-memory too, so an in-process lock covers every
writer. A second replica would need file locking on the share.

## The last activity

`lastEnvActivity` is the newest instant of real use the controller has learned of (D287,
[env-activity.md](../../../docs/architecture/env-activity.md)): a worker's reported last use, or the
moment the controller let go of a live status that said the env was in use
([notifications.md](../surfaces/notifications.md#the-environments-last-activity)). Its one writer is
`record_activity`, which moves it forward only and writes only when it moves. No lifecycle op
touches it — `set_op` leaves it, unlike the pod-alive marker — so a stop, a start and a pod restart
all leave it where real use put it. It declines a missing record and one recorded `op=delete`:
`Storage.remove_env` unlinks the file without this lock, after `set_op(delete)` landed under it, so
declining that op inside the lock is what keeps a late write from putting back the record of an env
being torn down. A record from before the field reads `null`, and the first write adds the key.
