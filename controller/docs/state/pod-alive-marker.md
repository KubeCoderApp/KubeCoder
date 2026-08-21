# The pod-alive marker (`podAliveAt`)

> **Under the current `op`, the controller has observed this env's pod *alive*.**

That one fact, made durable on the env's [`metadata.json`](metadata-record.md). Live pod state exists
only in the in-memory `LiveCache`, so a controller restart erases it — and an env whose pod was
evicted then looks exactly like a bring-up that never had a pod. The marker is what tells those two
apart. It is the precondition every [departure and failed-pod verdict](../lifecycle/departure.md)
rests on, and the one thing that tells the [stuck-env pass](../lifecycle/stuck-env.md) to start a
pod-less env again rather than record an error against it. Absent (`null`, or the field missing)
means *no pod has been observed alive under the current op*, so a pod-less env is not by itself
evidence that anything departed.

The marker is written by `PodAliveObserver` (`pod_alive.py`) and cleared by `MetadataStore.set_op`,
and by nothing else.

## What counts as alive

`live.pod_liveness` is the single alive/terminating/failed/absent predicate, sitting in `live.py`
beside the pod extraction and the `FAILED_PHASES` set that
[status derivation](status-derivation.md) reads. **Alive** = the pod object is present, carries no
deletion timestamp, and is not in a failed phase. `Pending` and `Running` both count, ready or not: a
pod evicted before it ever went Ready still existed.

## Who stamps it, and from what evidence

Two observation points feed the observer: the watch's composed change hook (ahead of the event
reconciler) and the stuck-env pass, whose startup kick runs *after* the watch has warmed the cache and
so **backfills** every already-running env. It records *observation*, not creation — no bring-up need
have run in this process, and a controller deploy does not restart env pods.

**The cache is the trigger; an authoritative read is the evidence.** The `LiveCache` is written only
by the pods watch thread, so it is routinely stale in exactly the window that matters: between a
`delete_pod` returning and that pod's terminating `MODIFIED` arriving — an ordinary scheduling delay,
or an unbounded stream-reconnect gap — it still holds the **pre-deletion** snapshot of a pod that is
already dying. The hook meanwhile fires on any pod **or service** event and on every resync replay,
and a bring-up's own `create_service` replace fires one squarely inside that window. A stamp taken
from the cache alone would record "alive" for the very pod a `/stop` just deleted, re-opening the
`/stop` → `/start` false positive the marker exists to prevent. So the stamp **confirms against the
apiserver** before it writes: one `get_pod`, normalised through the watch's own `live_pod_from_obj`
extraction and classified by the same one predicate. A failed or timed-out confirmation simply does
not stamp — never latch on an unknown — and the next hook entry retries.

## Both exclusions are load-bearing

They are what make suppression *structural* rather than a list of special cases:

- a **terminating** pod never stamps. After `/stop` → `/start` — the routine restart — `set_op(start)`
  has cleared the marker while the *old* pod is still Terminating. If the dying pod could re-stamp it,
  a departure verdict would latch a false error on every restart.
- a **failed** pod never stamps. On a Retry against an evicted corpse, `set_op(start)` clears the
  marker while the corpse is still present. If the corpse could stamp it, the failed-pod recorder
  would re-fire during the operator's own Retry — which is the Retry that actually happens.

## `set_op` clears it, and nothing else does

`append_issue`, `clear_issues`, `clear_error_issues` and `set_name` all preserve it. That is what
makes every commanded pod removal quiet: stop, kill, delete and the compensating delete after a
supersede all record their op **before** touching the pod, so the marker is already gone by the time
the pod is. A create writes a brand-new record, unstamped by construction.

**This is the invariant the departure and failed-pod passes rest on.** The marker says "it was alive
under this op"; their confirming read says "it is not alive now"; the difference between those two
facts *is* the incident, and nothing else in the system is.

The same clearing is what bounds the [stuck-env pass](../lifecycle/stuck-env.md) to a **single**
automatic bring-back: the start it issues records an op, so the evidence that selected the env is
gone before any later pass reads it. Nothing else holds that rule, so a path that brought an env up
*without* recording an op first would silently un-bound it.

## The evidence is bound to the op *instance*

The confirming read takes time and the record is mutable while it is in flight. A restart
(`set_op(stop)` → `delete_pod` → `set_op(start)`) can run to completion during that round trip, and it
holds no job slot, so nothing else suppresses it. Because it returns `op` to the *value* `start`, an
in-lock check that only asked "is this still a bring-up op?" would write the **old** pod's evidence
under the **new** start — the marker would claim a pod that is already gone, and the departure
detector would page the operator on a healthy restart. So the stamp captures
[`op_instance`](metadata-record.md) — `(op, opSetAt)` — *before* the read and writes only if the record
is still that same instance: atomic on the op's identity, not merely its value.

The write half is therefore a read-check-write **inside** the store's per-env lock: re-read, check the
instance is unchanged and the marker still absent, write. A `set_op` racing it either lands first (the
stamp sees a new instance and declines) or waits (and then clears the marker the stamp just wrote), so
the record can never carry another op's evidence. The apiserver read is taken *outside* the lock —
the lock is held across the store's own file IO and nothing else, the ordering rule in
[gate.md](../lifecycle/gate.md) — which is precisely why the instance check has to exist. The other
decline is a different event and says so in the log: a **concurrent observation** of the same instance
may have stamped first, which is routine at controller start when the hook and the backfill are both
live on the same unstamped envs; that evidence is redundant, and the marker *is* set.

## Writes — and confirming reads — are transitions

The gates run cheapest-first. The cache check is free; the record read then short-circuits any
**already-stamped** env, so it never reaches the apiserver again; only an env that is unstamped *and*
looks alive confirms — essentially once per bring-up, when its new pod comes up. Steady state is one
record read per hook entry, zero writes and zero k8s reads.

That read is the first synchronous network IO on the watch thread, bounded by the imperative client's
deadline ([imperative-client.md](../kubernetes/imperative-client.md)); an apiserver slower than that
has already broken the watch itself, which the crash-only watchdog polices ([watch.md](watch.md)). A
slow read cannot produce a *wrong* stamp: the op-instance check turns lateness into a declined stamp,
retried on the next hook entry.
