"""The pod-alive marker — *"under the current op, the controller observed this env's pod alive"*
(slice 082).

Pod state lives only in the in-memory :class:`~kubecoder_controller.live.LiveCache`, so a controller
restart erases it — and an env whose pod was evicted then looks exactly like a bring-up that never
had a pod. This module records the missing fact **durably**, on the env's ``metadata.json``
(``podAliveAt``), from the same observations the cache is fed by.

**What it records.** Evidence of *observation*, not of creation: the stamp fires on seeing an
**alive** pod (:func:`~kubecoder_controller.live.pod_liveness`) under a bring-up op — no bring-up
need have run in this process. That is what reaches envs that were already running before the field
existed (a controller deploy does not restart env pods), and it is why the stuck-env pass — which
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

**Evidence is bound to the op *instance* it was gathered under.** The confirming read takes time,
and the record is mutable while it is in flight: the restart (``set_op(stop)`` →
``delete_pod`` → ``set_op(start)``) can run to completion during that round trip, and it holds **no
job slot**, so nothing else suppresses it. Checking only that the op is *still* ``create``/``start``
would then let evidence about the **old** pod land under the **new** start — the marker would claim
a pod that no longer exists, and the departure detector would page the operator on a healthy
restart. So the stamp captures the op instance (``EnvMetadata.op_instance`` — the op **and** its
``op_set_at`` recording stamp) before the read, and the in-lock check requires the record to still
be that same instance. Atomic on the op's *identity*, not merely its value: the check-then-act
INVARIANT.md forbids, closed one level up. The departure detector (``departure.py``) carries the
same instance across the same window, for the same reason.

**The write half is serialised.** It runs inside the store's per-env lock
(``MetadataStore.locked``): re-read, re-check (instance unchanged, still unstamped), write. A
``set_op`` racing it either lands first (this stamp then sees a new instance and declines) or waits
(and then clears the marker this stamp just wrote) — the record can never end up carrying another
op's evidence. The re-check's *other* decline is a different event and says so: a **concurrent
observation** of the same op instance (the watch hook and the stuck-env backfill are both live at
controller start, on the same unstamped envs) may have stamped first, in which case the marker *is*
set, this attempt's evidence is redundant — it is the same evidence — and it simply declines. The
k8s read is deliberately taken **outside** the lock (the lock is held across the
store's own file IO and nothing else — the §6.6 lock-ordering rule), which is exactly why the
instance check has to exist.

**The cost, stated.** The confirming read is the first synchronous network IO on the watch thread,
so its exposure is worth saying out loud. Gate order is cheapest-first, and the marker bounds it: an
env whose cached pod is not alive costs nothing; an env that is **already stamped** stops at the
record read and issues **no** k8s read, ever. Only an env that is unstamped *and* looks alive
confirms — essentially once per bring-up, when its new pod comes up, plus the rare stale-cache blip.
The read is bounded (``IMPERATIVE_REQUEST_TIMEOUT_SECONDS``, k8s.py) and an apiserver slow enough to
matter has already broken the watch itself, which the crash-only watchdog polices. A slow read
cannot produce a *wrong* stamp — the op-instance check turns lateness into a declined stamp, retried
on the next hook entry — it can only delay one. Steady state: one record read per hook entry, zero
writes, zero k8s reads.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from . import naming
from .k8s import K8sClient
from .live import LiveCache, LivePod, PodLiveness, live_pod_from_obj, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, MetadataStore

logger = logging.getLogger(__name__)


def _stampable(meta: EnvMetadata) -> bool:
    """The record accepts a stamp: it is under a bring-up op and carries no marker yet (the marker
    is a *transition* — an already-stamped env is never re-written)."""
    return meta.op in BRINGUP_OPS and meta.pod_alive_at is None


def pod_snapshot_now(k8s: K8sClient, env_id: str) -> LivePod | None:
    """The env's pod as the apiserver has it *now* — **the confirming read**, and the only one in
    the tree: the marker's stamp takes it before it writes, the last-Ready restart watermark's stamp
    (``ready_watermark.py``) takes it before it records a position, and the departure detector
    (``departure.py``) takes it before it records a verdict. One seam, so they can never disagree
    about what the cluster says.

    The pod name is deterministic (it *is* the env-id, ``naming.pod_name``), so a single read
    settles the question. It hands back the **snapshot**, not just the verdict, because one caller
    needs more than the verdict: the failed-pod recorder names the pod's *own* reason (``Evicted``)
    in the error it records, and re-reading the pod to get it would be a second round trip against a
    world that has moved. Normalised through the same ``live_pod_from_obj`` extraction the watch
    uses (a ``V1Pod`` in production, a dict in ``FakeCoreV1``); an absent pod (404 → ``None``) stays
    ``None`` and classifies as :attr:`PodLiveness.absent`."""
    obj = k8s.get_pod(naming.pod_name(env_id))
    if obj is None:
        return None
    return live_pod_from_obj(obj)


def pod_now(k8s: K8sClient, env_id: str) -> PodLiveness:
    """The confirming read's **verdict** — :func:`pod_snapshot_now` classified by the one predicate
    (``live.pod_liveness``). What a caller that only asks *"is this pod alive now?"* wants."""
    return pod_liveness(pod_snapshot_now(k8s, env_id))


class PodAliveObserver:
    """Maintains the durable pod-alive marker from live-cache observations, confirmed against the
    apiserver.

    Wired into the composed watch change hook (ahead of the reconciler, in both composition roots)
    and into the stuck-env pass, which backfills every already-running env at controller start."""

    def __init__(self, metadata_store: MetadataStore, cache: LiveCache, k8s: K8sClient) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._k8s = k8s

    def observe(self, env_id: str) -> None:
        """Record that ``env_id``'s pod is alive, if the cluster says it is and the record is an
        unstamped bring-up. A no-op otherwise.

        Never raises: it runs on the watch thread (and on the stuck-env pass), where one env's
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
        if not _stampable(meta):
            return
        # The op INSTANCE the evidence is about to be gathered under (``EnvMetadata.op_instance``).
        # The whole point of carrying it: the op's *value* is not enough — a ``/stop`` → ``/start``
        # returns it to ``start``, and evidence taken under the old start must not land under the
        # new one.
        observed_under = meta.op_instance

        # Gate 3 — the confirming read (authoritative, rare). The cached snapshot may predate a
        # delete that has already happened; only the apiserver can say the pod is alive *now*.
        #
        # READ #1 (slice 082): this read decides whether DURABLE evidence is written, and that
        # marker is the precondition for every later branch in this slice — including the loud ones.
        # So all four of its outcomes are logged, HERE rather than inside ``pod_now`` /
        # ``pod_snapshot_now``: the detector takes the very same read for the opposite reason (may I
        # latch a durable error?), and a line at the shared seam could not tell the two apart.
        liveness = pod_now(self._k8s, env_id)
        if liveness is not PodLiveness.alive:
            logger.info(
                "env %s: pod-alive marker not set — the confirming read says the pod is %s",
                env_id,
                liveness,
            )
            return

        # The write half, as ONE unit against the record: re-read inside the store's per-env lock
        # and write only if the record is STILL the one the evidence belongs to — same op instance,
        # still unstamped. A ``set_op`` that landed while the read was in flight (the restart's
        # ``set_op(stop)`` → ``delete_pod`` → ``set_op(start)`` is the sequence that matters, and it
        # holds no job slot) changes the instance, so the stamp declines and the
        # marker stays clear — no branch can fire until the NEW pod is observed alive. A ``set_op``
        # that lands after this write is serialised behind the lock and clears the marker itself.
        # Either way the record can never carry evidence gathered under a different op.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return
            if meta.op_instance != observed_under:
                # The decline the read itself cannot see: the op instance moved under it (a /stop →
                # /start racing the read). The marker stays CLEAR — the evidence is about the old
                # pod. Worth a line: it is what an operator staring at a marker-less running env is
                # looking for.
                logger.info(
                    "env %s: pod-alive marker not set — the pod read alive but the record moved "
                    "under the read (op=%s, marker=%s)",
                    env_id,
                    meta.op,
                    meta.pod_alive_at,
                )
                return
            if not _stampable(meta):
                # The OTHER decline, and a different event entirely: the instance is unchanged (so
                # the op is still the bring-up gate 2 saw), which leaves exactly one way for the
                # record to have become unstampable — a CONCURRENT observer stamped it. Both of
                # observe()'s production callers run at controller start (the watch hook warms the
                # cache and fires; the stuck-env pass backfills every already-running env), so two
                # observations of one unstamped, alive env routinely clear gate 2 together and both
                # confirm. The loser's evidence is redundant — it is the same evidence — so it
                # declines, and the marker IS set. Saying "not set", or blaming a /stop → /start
                # that never happened, would be a line contradicting its own args.
                logger.info(
                    "env %s: pod-alive marker already set by a concurrent observation of the same "
                    "op — this stamp is redundant and declined (op=%s, marker=%s)",
                    env_id,
                    meta.op,
                    meta.pod_alive_at,
                )
                return
            self._meta.write(meta.model_copy(update={"pod_alive_at": datetime.now(UTC)}))
        logger.info("env %s: pod observed %s — pod-alive marker set", env_id, liveness)
