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

**The watermark must never outlive the pod it was taken from.** A replacement pod starts k8s'
counters at zero, so a watermark carried over from its predecessor reads as a NEGATIVE delta and
silences that env permanently. Three guards close that, all of them the pod-alive marker's:

- ``set_op`` clears the field on any op change (``metadata.py``), and every commanded pod removal
  records its op before touching the pod.
- The stamp **confirms against the apiserver** before it writes. The cache is written only by the
  pods watch thread, so between a ``delete_pod`` returning and that pod's terminating ``MODIFIED``
  landing it still holds the pre-deletion snapshot of a pod that is already dying — and the change
  hook is entered from any pod *or service* event, so an observation fires squarely inside that
  window. What is recorded is the **confirmed** pod's position, never the cached snapshot's.
- The evidence is **bound to the op instance** it was gathered under (``EnvMetadata.op_instance``),
  captured before the read and re-checked inside the per-env lock immediately before the write. The
  restart (``set_op(stop)`` → ``delete_pod`` → ``set_op(start)``) holds no job slot, so it can run
  to completion during the read's round trip; without this check the outgoing pod's position would
  land under the incoming pod's op.

**Writes are transitions, and so is the confirming read.** An env whose record already carries the
position just observed does nothing further: one lock-free record read gates both the apiserver
confirmation and the write, so a steady-state Ready env reaches neither the network nor the disk.
That is an economy of the unchanged case only — it never buys out a guard above.
"""

from __future__ import annotations

import logging

from .k8s import K8sClient
from .live import LiveCache, LivePod, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, MetadataStore
from .pod_alive import pod_snapshot_now

logger = logging.getLogger(__name__)


def _ready_position(pod: LivePod | None) -> dict[str, int] | None:
    """Where ``pod``'s containers stand *if* it is a pod a watermark may be taken from — alive
    (present, not terminating, not a corpse) **and** Ready. ``None`` for anything else.

    Liveness is asked through the one predicate (``live.pod_liveness``), so a Ready pod that is on
    its way out is declined here rather than in a hand-rolled test of its own: its counters belong
    to the pod being replaced."""
    if pod is None or pod_liveness(pod) is not PodLiveness.alive or not pod.ready:
        return None
    return dict(pod.container_restarts)


def _stampable(meta: EnvMetadata, position: dict[str, int]) -> bool:
    """The record accepts ``position``: it is under a bring-up op (the ops a running pod belongs to
    — ``BRINGUP_OPS``, shared with the pod-alive marker) and does not already carry it."""
    return meta.op in BRINGUP_OPS and meta.restarts_at_last_ready != position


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
        position = _ready_position(self._cache.get_pod(env_id))
        if position is None:
            return
        try:
            self._stamp(env_id, position)
        except Exception:  # noqa: BLE001 — one env's stamp must never break the watch hook
            logger.exception("last-Ready watermark stamp failed for env %s", env_id)

    def _stamp(self, env_id: str, cached_position: dict[str, int]) -> None:
        # Gate 2 — the record (one lock-free read). A record already carrying the observed position
        # stops here, so a steady-state Ready env never reaches the apiserver: the write AND the
        # confirming read are transitions.
        meta = self._meta.read(env_id)
        if meta is None:
            return  # the env folder raced away under a delete — a no-op, not a crash
        if not _stampable(meta, cached_position):
            return
        # The op INSTANCE the evidence is about to be gathered under: the op's *value* is not
        # enough, because a ``/stop`` → ``/start`` returns it to ``start`` and the outgoing pod's
        # counters must not land under the incoming pod.
        observed_under = meta.op_instance

        # Gate 3 — the confirming read (authoritative, rare). The cached snapshot may predate a
        # delete that has already happened, and its counters would then belong to a pod that is
        # already dying. Only the apiserver can say what is Ready *now*, so the position written
        # below is the confirmed pod's, never the cached one's.
        confirmed = _ready_position(pod_snapshot_now(self._k8s, env_id))
        if confirmed is None:
            logger.info(
                "env %s: last-Ready watermark not stamped — the confirming read does not show a "
                "Ready pod",
                env_id,
            )
            return

        # The write half, as ONE unit against the record: re-read inside the store's per-env lock
        # and write only if the record is STILL the one the evidence belongs to. A ``set_op`` that
        # landed while the read was in flight changes the instance, so the stamp declines; one that
        # lands after this write is serialised behind the lock and clears the watermark itself.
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
                # The instance is unchanged, so the only way the record can already carry this
                # position is a concurrent observation of the same pod — the watch hook and the
                # stuck-env backfill are both live at controller start. Same evidence, so this
                # attempt is redundant and simply declines.
                return
            self._meta.write(meta.model_copy(update={"restarts_at_last_ready": confirmed}))
        logger.info(
            "env %s: pod observed Ready — last-Ready watermark set to %s", env_id, confirmed
        )
