# The last-Ready restart watermark (`restartsAtLastReady`)

> **Where this env's pod's containers' restart counters stood the last time the controller observed
> that pod *Ready* — and which pod that was.**

That fact, made durable on the env's [`metadata.json`](metadata-record.md). It exists so a crash-loop
verdict can be taken on a pod that **has** served: the count that verdict is about is *restarts taken
with no Ready in between*, and Kubernetes keeps only a container's last run, so no snapshot of a
served pod carries it. The watermark is where the counting starts; the delta is subtracted from it on
every read ([status-derivation.md](status-derivation.md)).

It has to be durable for the reason the [pod-alive marker](pod-alive-marker.md) does: live pod state
exists only in the in-memory `LiveCache`, so a controller restart would erase the baseline and the
env would go back to reading as an unexplained bring-up. Absent (`null`, or the field missing) means
*no pod has been observed Ready*, so no delta can be taken and the env reads exactly as it did before
the field existed. **Absence is not evidence.**

The watermark is written by `ReadyWatermarkObserver` (`ready_watermark.py`), and by nothing else.

## A durable input, never a durable verdict

Nothing sticky is recorded here (D046). The diagnosis is re-derived on every read and is gone on the
first read after the pod goes Ready — and that same Ready **re-stamps** the watermark, which takes
the delta back to zero. This is where it parts company with the pod-alive marker, which is a one-shot
transition: a pod that goes Ready, loops, and comes back Ready re-stamps every time, so a recovery
leaves nothing behind to un-do.

## What is recorded

`ReadyWatermark` (`metadata.py`) is a `podUid` plus a `restarts` map — container name → that
container's **own** restart count, the native service sidecars
(`status.init_container_statuses`) beside the main containers. It is read off
`LivePod.container_restarts`, which pairs each container the pod reports a status for with its own
count, raw: no condition is consulted and no container is skipped, because the field answers *where
does the counting stand* rather than *is this pod looping*.

**Per container, not a sum.** A delta on `LivePod.restart_count` — main containers only,
`pod.restartCount` on the wire and one third of the `environment.restarted` fingerprint — would read
three containers restarting once each as one container looping three times, and would not see a
sidecar at all. It is the same shape, and for the same two reasons, as the never-Ready side's
`crash_loop_restarts` ([status-derivation.md](status-derivation.md)).

**Raw, where the never-Ready side is filtered.** The two exclusions `_crash_loop_restarts` makes by
hand cancel themselves out in a subtraction: a completed init container's frozen count stands
identically on both sides of a delta, and so does the history of a pod that has served.

## Who stamps it, and from what evidence

The same two observation points that feed the [pod-alive marker](pod-alive-marker.md), composed
immediately after it: the watch's change hook (ahead of the event reconciler —
[watch.md](watch.md)) and the [stuck-env pass](../lifecycle/stuck-env.md), whose startup kick runs
after the watch has warmed the cache and so **backfills** every already-running env. The backfill is
the only observation point an env whose pod has been Ready since before the field existed ever
reaches, because such a pod fires no watch events of its own.

The cache is the trigger and an authoritative read is the evidence, exactly as for the marker: the
`LiveCache` is written only by the pods watch thread, so between a `delete_pod` returning and that
pod's terminating `MODIFIED` arriving it still holds the pre-deletion snapshot of a pod that is
already dying — and the hook fires on any pod **or Service** event, so an observation lands squarely
inside that window. The stamp therefore **confirms against the apiserver** first (`pod_snapshot_now`,
the one confirming read in the tree), and what it writes is always the *confirmed* pod's position,
never the cached one's. A failed or timed-out confirmation simply does not stamp; the next hook entry
retries.

**A pod must be alive *and* Ready to move it.** Liveness is asked through the one `live.pod_liveness`
predicate, so a Ready pod that is already terminating is declined here rather than by a hand-rolled
test of its own — its counters belong to the pod being replaced. The op gate is `BRINGUP_OPS`, shared
with the marker.

## Identity is what invalidates it — not the op

A replacement pod starts Kubernetes' counters at zero, so subtracting a position across a pod
replacement measures one pod's history against another's: below the live position it invents a loop
out of restarts this pod never took, and above it the delta goes negative, which reads as *not
looping* and silences that env for as long as the pod lives. So the fact **names its subject**.
`ReadyWatermark.pod_uid` is the apiserver's identity for the pod object (`LivePod.uid`), which a
same-named replacement never inherits, and a reader holding any other pod reads the watermark as
absent — the same reading as no watermark at all. That comparison is the consumer's
([status-derivation.md](status-derivation.md)); it needs no `None` guard beside it, because the
apiserver assigns a uid to every pod it accepts.

**`set_op` does not clear it**, and that is the deliberate difference from the pod-alive marker,
whose clearing is what makes every commanded pod removal quiet. An op change is not a pod change:
`/start` is the Retry the operator is offered on a diagnosed env, and a Retry against a live pod is a
create no-op that leaves that pod and its counters exactly where they are
([imperative-client.md](../kubernetes/imperative-client.md)). Clearing there would drop the baseline
of a pod that goes on looping — and a pod that never reads Ready again can never restore it, so the
diagnosis the Retry was offered *from* would vanish on the first press.

## The evidence is still bound to the op instance

The confirming read takes time and the record is mutable while it is in flight. The routine restart —
`set_op(stop)` → `delete_pod` → `set_op(start)` — holds no job slot, so nothing else suppresses it,
and because it returns `op` to the *value* `start` an in-lock check that only asked "is this still a
bring-up op?" would land the outgoing pod's stamp on top of the incoming pod's own. So the stamp
captures [`op_instance`](metadata-record.md) before the read and re-checks it inside the store's
per-env lock immediately before the write, declining with a log line if the record moved. Identity
answers "is this watermark about the live pod"; the instance check keeps the record about the
**current** pod as it is being written.

The in-lock re-check of the *position* is a second, distinct decline. The pre-read record check below
compares the record against the **cached** position where this one compares it against the
**confirmed** one, so a cache lagging the cluster by a restart reaches it with no second observer
anywhere. A concurrent observation of the same pod lands there too — the hook and the backfill are
both live at controller start. Either way the position is recorded already and the attempt
declines.

## Writes — and confirming reads — are transitions

The gates run cheapest-first. The cache check is free, and a pod-less, dying or not-yet-Ready env
stops there — which is every event a crash-looping env produces. One lock-free record read then
short-circuits an env already carrying the observed position, so a steady-state Ready env reaches
neither the apiserver nor the disk. Only a *change* confirms and writes. That is an economy of the
unchanged case; it never buys out a guard above.

The observer never raises: it runs on the watch thread and on the stuck-env pass, where one env's
store error or apiserver blip must not take the caller down. A failure logs and does not stamp.
