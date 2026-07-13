"""The pod-alive marker — *"under the current op, the controller observed this env's pod alive"*
(slice 082).

Pod state lives only in the in-memory :class:`~kubecoder_controller.live.LiveCache`, so a controller
restart erases it — and an env whose pod was evicted then looks exactly like a bring-up that never
had a pod. This module records the missing fact **durably**, on the env's ``metadata.json``
(``podAliveAt``), from the same observations the cache is fed by.

**What it records.** Evidence of *observation*, not of creation: the stamp fires on seeing an
**alive** pod (:func:`~kubecoder_controller.live.pod_liveness`) under a bring-up op — no bring-up
need have run in this process. That is what reaches envs that were already running before the field
existed (a controller deploy does not restart env pods), and it is why the recovery pass — which
runs its startup kick *after* the watch warms the cache — is the backfill for every running env.

**The cache is the trigger; the confirming read is the evidence.** The cache is lossy and stale by
construction (``watch.md``): it is written only by the pods watch thread, so between a
``delete_pod`` returning and that pod's terminating ``MODIFIED`` being delivered — an ordinary
scheduling delay, or an unbounded ``list → watch → relist`` reconnect gap — it still holds the
**pre-deletion** snapshot of a pod that is already dying. The hook, meanwhile, is entered from *any*
pod **or service** event (and from every resync replay), and a bring-up's own ``create_service``
replace fires one squarely inside that window. A stamp taken from the cache alone would therefore
record "alive" for the very pod a ``/stop`` just deleted — re-opening the ``/stop`` → ``/start``
false positive the marker exists to make impossible. So the stamp **confirms against the apiserver**
before it writes: one ``get_pod``, normalised through the same ``live_pod_from_obj`` extraction the
watch uses, and classified by the same one predicate. The marker means what it says — the pod *was*
alive, as of a read that could see it.

**The two exclusions are load-bearing**, and they hold on the confirmed pod, not the cached one. A
**terminating** pod never stamps: after ``/stop`` → ``/start`` (the routine restart — ``start()``
proceeds on a ``stopping`` env), ``set_op(start)`` has cleared the marker while the *old* pod is
still Terminating; if the dying pod could re-stamp it, an uncommanded-departure detector would latch
a false error on every restart. A **failed** pod never stamps: on a Retry against an evicted corpse,
``set_op(start)`` clears the marker while the corpse is still present; if the corpse could stamp it,
the failed-pod recorder would re-fire during the operator's own Retry.

**The stamp is atomic against a racing op change.** The write half runs inside the store's per-env
serialisation (``MetadataStore.locked``): re-read the record, check the op is *still* a bring-up op
and the marker is *still* absent, write. So a concurrent ``set_op`` can neither be rolled back by
the stamp nor slip between its check and its write — and because every commanded pod removal records
its op *first*, a commanded removal racing the confirming read ends with the marker cleared either
way. The k8s read is deliberately taken **outside** the lock (the lock is held across the store's
own file IO and nothing else — the §6.6 lock-ordering rule).

**The cost, stated.** Gate order is cheapest-first, so the reads are bounded by the marker itself:
an env whose cached pod is not alive costs nothing; an env that is **already stamped** stops at the
record read and issues **no** k8s read, ever. Only an env that is unstamped *and* looks alive
confirms — i.e. essentially once per bring-up, at the moment the new pod comes up, plus the rare
stale-cache blip. Steady state is one record read per hook entry and zero writes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from . import naming
from .k8s import K8sClient
from .live import LiveCache, PodLiveness, live_pod_from_obj, pod_liveness
from .metadata import BRINGUP_OPS, MetadataStore

logger = logging.getLogger(__name__)


class PodAliveObserver:
    """Maintains the durable pod-alive marker from live-cache observations, confirmed against the
    apiserver.

    Wired into the composed watch change hook (ahead of the reconciler, in both composition roots)
    and into the recovery pass, which backfills every already-running env at controller start."""

    def __init__(self, metadata_store: MetadataStore, cache: LiveCache, k8s: K8sClient) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._k8s = k8s

    def observe(self, env_id: str) -> None:
        """Record that ``env_id``'s pod is alive, if the cluster says it is and the record is an
        unstamped bring-up. A no-op otherwise.

        Never raises: it runs on the watch thread (and on the recovery pass), where one env's
        failure — a store error, an apiserver blip on the confirming read — must not take the caller
        down. A failed confirmation simply does not stamp; the next hook entry retries."""
        # Gate 1 — the cache (free). A pod-less or dying-looking env stops here on every event.
        if pod_liveness(self._cache.get_pod(env_id)) is not PodLiveness.alive:
            return
        try:
            self._stamp(env_id)
        except Exception:  # noqa: BLE001 — one env's stamp must never break the watch hook
            logger.exception("pod-alive stamp failed for env %s", env_id)

    def _stamp(self, env_id: str) -> None:
        # Gate 2 — the record (one lock-free read). An already-stamped env stops here, so the
        # steady state never reaches the apiserver: writes AND confirming reads are transitions.
        meta = self._meta.read(env_id)
        if meta is None:
            return  # the env folder raced away under a delete — a no-op, not a crash
        if meta.op not in BRINGUP_OPS or meta.pod_alive_at is not None:
            return

        # Gate 3 — the confirming read (authoritative, rare). The cached snapshot may predate a
        # delete that has already happened; only the apiserver can say the pod is alive *now*.
        if self._pod_now(env_id) is not PodLiveness.alive:
            return

        # The write half, as ONE unit against the record: the op is re-read *inside* the store's
        # per-env lock, so a ``set_op`` racing this stamp either lands first (and this stamp then
        # sees the new op and declines) or waits (and then clears the marker this stamp just
        # wrote). It can never end up as {op: <new>, marker: present}.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return
            if meta.op not in BRINGUP_OPS or meta.pod_alive_at is not None:
                return
            self._meta.write(meta.model_copy(update={"pod_alive_at": datetime.now(UTC)}))
        logger.info("env %s: pod observed alive (pod-alive marker set)", env_id)

    def _pod_now(self, env_id: str) -> PodLiveness:
        """The env's pod as the apiserver has it *now*, classified by the one predicate. The pod
        name is deterministic (it is the env-id), so one read settles the question. The raw object
        is a ``V1Pod`` model in production and a plain dict in ``FakeCoreV1``, so it is normalised
        through the watch's own ``live_pod_from_obj`` extraction — never a hand-rolled walk."""
        obj = self._k8s.get_pod(naming.pod_name(env_id))
        if obj is None:
            return PodLiveness.absent
        return pod_liveness(live_pod_from_obj(obj))
