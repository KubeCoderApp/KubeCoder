"""The last-Ready restart watermark — *"where this env's pod's containers stood the last time the
controller observed the pod Ready"* (slice 184).

A crash-loop verdict counts **restarts taken with no Ready in between**. On a pod that has never
been Ready the k8s counter already is that number (``live._crash_loop_restarts``); on a pod that
HAS been Ready nothing in a snapshot can recover it, because k8s keeps only a container's last run.
The missing piece is the position the counter stood at when the pod last served, and it has to be
**durable**: pod state lives only in the in-memory :class:`~kubecoder_controller.live.LiveCache`, so
a controller restart erases it and the env would go back to reading as an unexplained bring-up. So
it is recorded on the env's ``metadata.json`` (``restartsAtLastReady``), from the same observations
the cache is fed by, exactly as the pod-alive marker is (``pod_alive.py``).

**A durable input, not a durable diagnosis.** Nothing sticky is recorded here: the watermark is
where the counting starts, and the verdict is subtracted from it live on every read. A pod that
comes back Ready re-stamps and takes that delta straight back to zero, which is why this is **not**
a one-shot transition the way the pod-alive marker is.

**Per-container, sidecars included.** The recorded position is a map from container name to that
container's own restart count (``LivePod.container_restarts``), not a sum: a delta on the summing
wire field would read three containers restarting once each as one container looping three times,
and would not see a native service sidecar at all.

**The watermark must never read as a pod it was not taken from.** A replacement pod starts k8s'
counters at zero, so a position subtracted across a pod replacement goes NEGATIVE, which reads as
"not looping" and silences that env permanently. Three guards close that:

- The watermark **names its pod** (``ReadyWatermark.pod_uid`` — the apiserver's identity for the
  pod object, which a same-named replacement never inherits), so a reader holding any other pod
  reads it as absent. Identity rather than an op change, because an op change is not a pod change:
  ``/start`` is the Retry the operator is offered for a diagnosed env, and a Retry against a live
  pod is a create no-op that leaves that pod in place (``k8s.create_pod``) — a clearer there would
  drop the baseline of a pod that goes on looping and can never read Ready again to restore it.
- The stamp **confirms against the apiserver** before it writes. The cache is written only by the
  pods watch thread, so between a ``delete_pod`` returning and that pod's terminating ``MODIFIED``
  landing it still holds the pre-deletion snapshot of a pod that is already dying — and the change
  hook is entered from any pod *or service* event, so an observation fires squarely inside that
  window. What is recorded is the **confirmed** pod's position, never the cached snapshot's.
- The evidence is **bound to the op instance** it was gathered under (``EnvMetadata.op_instance``),
  captured before the read and re-checked inside the per-env lock immediately before the write. The
  restart (``set_op(stop)`` → ``delete_pod`` → ``set_op(start)``) holds no job slot, so it can run
  to completion during the read's round trip; without this check the outgoing pod's stamp would
  land on top of the incoming pod's own.

**Writes are transitions, and so is the confirming read.** An env whose record already carries the
position just observed does nothing further: one lock-free record read gates both the apiserver
confirmation and the write, so a steady-state Ready env reaches neither the network nor the disk.
That is an economy of the unchanged case only — it never buys out a guard above.
"""

from __future__ import annotations

import logging

from .k8s import K8sClient
from .live import LiveCache, LivePod, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, MetadataStore, ReadyWatermark
from .pod_alive import pod_snapshot_now

logger = logging.getLogger(__name__)


def _watermark(pod: LivePod | None) -> ReadyWatermark | None:
    """The watermark ``pod`` stands for *if* it is a pod one may be taken from — alive (present,
    not terminating, not a corpse) **and** Ready. ``None`` for anything else.

    Liveness is asked through the one predicate (``live.pod_liveness``), so a Ready pod that is on
    its way out is declined here rather than in a hand-rolled test of its own: its counters belong
    to the pod being replaced."""
    if pod is None or pod_liveness(pod) is not PodLiveness.alive or not pod.ready:
        return None
    return ReadyWatermark(pod_uid=pod.uid, restarts=dict(pod.container_restarts))


def _stampable(meta: EnvMetadata, watermark: ReadyWatermark) -> bool:
    """The record accepts ``watermark``: it is under a bring-up op (the ops a running pod belongs
    to — ``BRINGUP_OPS``, shared with the pod-alive marker) and does not already carry it."""
    return meta.op in BRINGUP_OPS and meta.restarts_at_last_ready != watermark


class ReadyWatermarkObserver:
    """Maintains the durable last-Ready restart watermark from live-cache observations, confirmed
    against the apiserver.

    Wired into the composed watch change hook (ahead of the reconciler, in both composition roots)
    and into the stuck-env pass, which backfills every already-running env at controller start —
    the only observation point an env whose pod has been Ready since before the field existed ever
    reaches, because such a pod fires no watch events of its own."""

    def __init__(self, metadata_store: MetadataStore, cache: LiveCache, k8s: K8sClient) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._k8s = k8s

    def observe(self, env_id: str) -> None:
        """Record where ``env_id``'s containers stand, if the cluster says the pod is Ready and the
        record does not already say so. A no-op otherwise.

        Never raises: it runs on the watch thread (and on the stuck-env pass), where one env's
        failure — a store error, an apiserver blip on the confirming read — must not take the
        caller down. A failed confirmation simply does not stamp; the next hook entry retries."""
        # Gate 1 — the cache (free). A pod-less, dying or not-yet-Ready env stops here on every
        # event, which is every event a crash-looping env produces.
        cached = _watermark(self._cache.get_pod(env_id))
        if cached is None:
            return
        try:
            self._stamp(env_id, cached)
        except Exception:  # noqa: BLE001 — one env's stamp must never break the watch hook
            logger.exception("last-Ready watermark stamp failed for env %s", env_id)

    def _stamp(self, env_id: str, cached: ReadyWatermark) -> None:
        # Gate 2 — the record (one lock-free read). A record already carrying the observed
        # watermark stops here, so a steady-state Ready env never reaches the apiserver: the write
        # AND the confirming read are transitions.
        meta = self._meta.read(env_id)
        if meta is None:
            return  # the env folder raced away under a delete — a no-op, not a crash
        if not _stampable(meta, cached):
            return
        # The op INSTANCE the evidence is about to be gathered under: the op's *value* is not
        # enough, because a ``/stop`` → ``/start`` returns it to ``start`` and the outgoing pod's
        # stamp must not land on top of the incoming pod's.
        observed_under = meta.op_instance

        # Gate 3 — the confirming read (authoritative, rare). The cached snapshot may predate a
        # delete that has already happened, and its counters would then belong to a pod that is
        # already dying. Only the apiserver can say what is Ready *now*, so what is written below
        # is the confirmed pod's watermark, never the cached one's.
        confirmed = _watermark(pod_snapshot_now(self._k8s, env_id))
        if confirmed is None:
            logger.info(
                "env %s: last-Ready watermark not stamped — the confirming read does not show a "
                "Ready pod",
                env_id,
            )
            return

        # The write half, as ONE unit against the record: re-read inside the store's per-env lock
        # and write only if the record is STILL the one the evidence belongs to. A ``set_op`` that
        # landed while the read was in flight changes the instance, so the stamp declines rather
        # than overwriting the record the new op's own pod will stamp.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return
            if meta.op_instance != observed_under:
                logger.info(
                    "env %s: last-Ready watermark not stamped — the pod read Ready but the record "
                    "moved under the read (op=%s)",
                    env_id,
                    meta.op,
                )
                return
            if not _stampable(meta, confirmed):
                # The record already carries the position the CONFIRMING read saw, which gate 2
                # cannot rule out on its own: it compares the record against the CACHED position,
                # and a cache lagging the cluster by a restart reaches here with no second observer
                # anywhere. A concurrent observation of the same pod lands here too — the watch
                # hook and the stuck-env backfill are both live at controller start. Either way the
                # position is recorded already, so this attempt is redundant and simply declines.
                return
            self._meta.write(meta.model_copy(update={"restarts_at_last_ready": confirmed}))
        logger.info(
            "env %s: pod observed Ready — last-Ready watermark set to %s (pod %s)",
            env_id,
            confirmed.restarts,
            confirmed.pod_uid,
        )
