# A corrupt `metadata.json` is repaired, not raised (D129)

The record in [metadata-record.md](metadata-record.md) is the one durable fact an env cannot be
rebuilt without, and a record that does not validate is a fault every reader of the share would
otherwise inherit from whichever one reached it first. The reader that most often reaches it is the
startup event baseline the lifespan awaits, where a raise is not one failed request but a control
plane that never comes up. So `MetadataStore.read` **repairs** such a record instead: the corrupt
bytes are preserved for inspection, the env is reseeded as errored, and one poison file degrades to
**one loud environment** rather than an outage.

## The seam is the read, and only unambiguous corruption takes it

The repair lives in `MetadataStore.read` because every reader of a record resolves through it — the
projection, the dead-weight index build that runs ahead of it, the startup baseline, and the
admission count. A guard at the projection alone would not cover `list`, which walks the index build
over every env id before projecting any of them (`store.py`, `dead_weight.py`).

`read` separates two failures that look alike at the file and mean opposite things — reading the
bytes and validating them are two steps precisely so that they can be told apart:

- **Bytes that were read and do not validate** — the unambiguous corruption fault, and the **only**
  thing that may quarantine.
- **A file that is absent, or that the OS refuses to read** — deliberately one answer, `None`, loud
  in the log and silent to Telegram. An OS-level read failure is usually transient and
  self-healing, and its most concrete case is a teardown removing the env folder under a concurrent
  projection: the existence check is not atomic with the read, so a deleted env surfaces here just
  as an unreadable one does. Reseeding on it would resurrect that env.

Exactly one consumer may not live with that conflation, and it discriminates for itself rather than
asking the read to: the [change reconciler](../surfaces/change-reconciler.md)'s vanish arm, which is
what turns a `None` into a departure a subscriber acts on. It confirms the record is off the share
before announcing one. Every other caller of `read` keeps this answer exactly as it stands.

## Quarantine and reseed

The repair runs under the env's own lock (re-entrant, so a mutator already holding it writes
straight through), re-reads the record inside it, and then

1. copies the corrupt bytes to the sibling `metadata.json.corrupt`, and
2. lands the reseeded record on `metadata.json` as an atomic replace.

`metadata.json` is **never vacated, not even briefly**. `list_env_ids` and `orphan_env_dirs` key on
the file existing and take no lock at all ([storage-and-metadata.md](storage-and-metadata.md)), so a
window with the path empty would drop the env out of `list`, the capacity view and the admission
count, and offer it to the orphan-folder sweep ([stuck-env.md](../lifecycle/stuck-env.md)) as a
remnant.

The re-read inside the lock is what makes the repair idempotent: two readers meeting the same poison
record quarantine **once**, and the loser reads back the winner's reseed.

The repair's own writes are guarded exactly like its read — an `OSError` from either leaves the
record reading as **absent** rather than raising into the baseline, which is the crash-loop this
whole mechanism exists to close. The reseed is written straight to the path and never through
`write()`, whose `mkdir` would rebuild an env folder a concurrent teardown had just removed.

**That no-resurrect guarantee holds only once the folder is gone.** Teardown unlinks `metadata.json`
*before* its `rmdir`, on purpose (D131), and a reseed landing in that window writes the record back:
the deleted env returns as `unknown/unknown` under `op=create`, the teardown's `rmdir` then fails
`ENOTEMPTY`, and neither delete-resume (`op != delete`) nor the orphan sweep (`metadata.json`
present again) reclaims it. Nothing excludes that interleave — `remove_env` takes no env lock — and
closing it is a lock-ordering change rather than a guard, so it stands open.

## What the reseed says, and what it refuses to invent

The reseed is the minimal record that describes *this env, errored, explaining itself*:

- **`op` is always `create`** and is never salvaged. `derive_status` branches on `stop`/`delete`
  *ahead* of the recorded-error short-circuit ([status-derivation.md](status-derivation.md)), so a
  salvaged `stop` would derive `stopping`/`stopped` and hide the very fault the reseed exists to
  surface. `envId` comes from the path, which is authoritative.
- **Identity is salvaged where the corrupt bytes still carry it.** A record that fails validation
  often still parses as JSON — one hand-edited field, one bad enum, a truncated tail — and `repo`,
  the display `name`, the managing client `managedBy` and `createdAt` are taken from it when they
  are there in the model's shape. Dropping the manager would put a client's environment back in
  the operator's list and in reach of a timer's pick. A *naive* `createdAt` is dropped rather than
  kept, because the projection compares it against the live pod's timezone-aware `startedAt`.
- **Where nothing is recoverable the value reads as unknown, never as a plausible one.** `repo`
  falls back to `unknown/unknown` — it reaches the wire as `Environment.repo`, so it must not name a
  repository nobody read — and `createdAt` to the epoch, because the repair's own clock would assert
  the env was created at the moment it broke and sort it newest in `list`.
- **One `error` issue** naming the preserved file and the two remedies (repair it on the share, or
  delete the env). It is the newest recorded error, so it is also the env's `status_reason`
  ([issues-channel.md](issues-channel.md)).
- **`quarantinedAt`**, the marker below.

`op=create` plus a recorded error derives `error`, and because the reseed is a *real* record every
reader carries on unmodified: the env is listed, projected, counted for admission exactly as any
other `error` env is — its status counts zero, and a pod it still has (the roll deliberately leaves
that one alone) holds its slot regardless ([admission.md](../lifecycle/admission.md)) — and shown in
the capacity view, with no special case of its own anywhere downstream.

## The repair pushes for itself

`MetadataStore.on_quarantine` is a settable attribute, defaulting to a no-op, that both composition
roots wire to `ChangeReconciler.publish_repaired` (`context.py` and `kubecoder_controller.testing` —
a parity test pins that they agree, since a root that forgot it would degrade silently).

The **repair** has to push, because nothing else will: the reads that most often meet a corrupt
record are the lifecycle services' own, which reconcile nothing afterwards, so the quarantined env
would sit on both state streams at its pre-corruption status until something unrelated moved it
([change-reconciler.md](../surfaces/change-reconciler.md)). `publish_repaired` is the narrow, declared exception to the
rule that the reconciler alone decides when a projection goes out, and it holds **no** reconciler
lock — the repair can fire from a read the reconciler itself takes while holding it.

A *mid-life* corruption attempts **two** publishes for the one fault — the repair's own, and the
reconcile that derived the same projection around it. They carry the same `Environment`, so each
hub's change gate collapses them to one frame, and the record is valid afterwards, so the next
reconcile is quiet.

## Nothing re-drives the env off the stand-in

`quarantinedAt` marks the whole record as the repair's stand-in — *the fields above are not this
environment's own facts* — and that is load-bearing rather than informational. The boot
[upgrade roll](../lifecycle/upgrade-roll.md) deliberately rolls an `error` env whose pod is still
alive, so without the marker it would tear down the operator's running pod, re-drive a bring-up
against a `repo` nobody read, and clear the quarantine error through `start()` on the same boot the
baseline found it. Its gate 5 declines a marked record instead, loudly.

`set_op` clears the marker and nothing else does — the same shape as the
[pod-alive marker](pod-alive-marker.md), and for the mirror-image reason: an operator-issued op is
exactly the decision the marker is waiting for. Every `set_op` call site is a surface-① lifecycle op
except the roll's own failure recorder, which sits behind gate 5.
