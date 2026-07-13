"""Uncommanded pod departure — the env's pod went away and **KubeCoder did not ask for it**
(slice 082, D154): an API eviction, a ``kubectl drain``, a plain ``kubectl delete pod``.

Env pods are imperative — nothing recreates one. Before this module, such an env flickered to
``starting`` (a pod-less bring-up op is a *pending* status, status.py), sat there for the recovery
pass's 300 s grace, and was then handed an error claiming *"the controller restarted
mid-bring-up"* — which was untrue. This detector catches the departure **the moment the pod starts
terminating**, while the pod is still there to prove it existed, and records an **honest** error.

**The policy: error + notify at once, never auto-re-drive.** The env reaches ``error`` within
seconds and the operator re-drives with the Retry they already have. The notification is the
existing ``environment.error`` event — already the only *loud* Telegram event (D107), so there is
no new EventType, no contract change, no bot change. An API eviction and a manual ``kubectl delete
pod`` are indistinguishable at the watch, so no policy branches on which one it was. **This module
creates no pod and submits no bring-up. Ever.**

**The invariant it rests on** (``recovery.md``, "the pod-alive marker"): the marker means *under
the current op, the controller observed this env's pod alive*, and ``MetadataStore.set_op`` is its
one clearer. So every branch here fires only when the marker is **present** and only after an
authoritative read confirms the pod is **not alive now**. The marker says "it was alive under this
op"; the read says "it is not alive now"; **the difference between those two facts is the
incident** — and nothing else in the system is. That is what makes suppression *structural* rather
than a list of special cases: every commanded pod removal (stop / kill / delete, the compensating
delete after a supersede) records its op **first**, so the marker is already gone by the time the
pod is, and a dying or dead pod is not evidence and cannot re-stamp it (``pod_alive.py``).

**Why a cache observation is never enough.** ``LiveCache`` is lossy by construction (``watch.md``):
``set_pod(env_id, None)`` *pops* the slot, so on a ``DELETED`` the cache always reads pod-absent;
``replace_pods`` swaps the whole map on any relist, and the pods and services threads relist
independently, so a services-thread relist can wipe a live env's pod entry; and the watch thread
handles events serially, so a stale snapshot can be processed long after the world moved on. The
cache is therefore only the **trigger**; one ``get_pod`` — normalised through the same
``live_pod_from_obj`` extraction the watch uses and classified by the same one predicate
(:func:`~kubecoder_controller.pod_alive.pod_now`) — converts *"the cache suggests trouble"* into
*"the cluster confirms it"*, as of the point of decision.

**Gate order is load-bearing**, cheapest and most decisive first (:meth:`DepartureDetector.check`):

1. **the cache** (free) — a healthy running env stops here, on every event, at zero IO cost. The
   mirror image of ``PodAliveObserver.observe``'s gate 1, so at most one of the two proceeds past
   its first gate on any one hook entry.
2. **the record** (one lock-free read: op, error and marker together) — a bring-up op, no error
   recorded (the latch: the error, once written, makes every later event a no-op), and **the marker
   present**. This gate precedes the read, so an env with no marker — an interrupted or
   not-yet-started bring-up: pod-less, error-less, and hit on *every* hook entry — never issues a
   k8s read at all. Without it, every stuck-bring-up env would read the apiserver on every hook
   entry for up to 300 s, to no purpose.
3. **the job slot** — defence-in-depth for the windows that open *outside* ``gate.job`` (the slot is
   acquired on the **worker** thread, so a merely *queued* bring-up holds nothing, unboundedly — no
   suppression argument here may rest on it). It carries the argument in exactly **one** place: the
   ``[delete → recreate]`` window ``create_pod`` opens on a dead same-named pod lies entirely
   *inside* ``gate.job``, so the slot is provably held for its whole length. There the gate is not
   defence-in-depth — it is *the* suppressor, which is why asking ``in_flight`` **once** is not
   enough: that is a point-in-time answer, and the decision is not a point. The **job epoch**
   (``EnvGate.job_epoch``) is captured with it and re-checked at the write, so a bring-up that runs
   *entirely inside* the confirming read cannot slip through the gap between the two ``None``\\ s it
   leaves behind. Keep both; do not weaken them.
4. **the confirming read** (authoritative, rare) — the pod name is deterministic (it *is* the
   env-id), so one read settles the question: **alive** → do not fire (healthy, or freshly
   recreated — this is what neutralises every lossy-cache shape); **terminating** or **absent** →
   record the departure; **failed** → left alone (the failed-pod recorder owns that outcome); a
   failed/timed-out read → do nothing, because the detector never latches on an unknown.

**The ``failed`` row is a cross-task interface, not an oversight.** A corpse (Failed phase — the
node-pressure eviction that leaves the pod object behind) is *present*, so it is not a departure;
its ``error`` status still derives purely from the phase (status.py), exactly as it always has, and
naming the eviction honestly is the failed-pod recorder's job. Until that lands there is no error
recorded for a corpse — and therefore **no latch**, so such an env re-confirms on every hook entry
(one ``get_pod`` per entry: the pod's own events, its Service's, and the ≤300 s resync replay). That
is the one shape whose read cost the error latch does *not* bound. It is small and it is temporary —
the recorder's error latches gate 2 like any other — but it is stated here rather than glossed,
because the cost argument below is otherwise untrue for it.

**The write half is serialised, and the verdict is bound to the op *instance* it was decided
from.** The gates above run **outside** the store lock — they must, because gate 4 is a network
round trip and the lock is never held across one (the §6.6 lock-ordering rule). So the record is
mutable for the whole decision, and the watch runs *two* threads that both enter the hook for the
same env while the API thread mutates it. Writing the verdict back on the strength of the gate-2
snapshot alone would be a **check-then-act**, and it would fire on a routine ``/stop``: the
operator's Stop lands mid-read, ``set_op(stop)`` clears the marker and deletes the pod, and the
stale verdict then latches a loud *"your pod was evicted"* error on a healthy, successfully stopped
env.

So ``_check`` captures the op instance (``EnvMetadata.op_instance`` — the op **and** its
``op_set_at`` recording stamp) before it decides, then re-reads and re-validates against it
**inside** ``MetadataStore.locked``, immediately before recording. Re-checking the op's *value*
there is not enough: a Retry landing mid-read clears the marker, recreates the pod and has it
**re-stamped**, so every value gate reads satisfied again — and the verdict, which is about the
*old* pod, would be recorded on an env that is running right now. Two ordering facts make the
suppression airtight: ``set_op`` refreshes ``op_set_at`` on every call, so no two recordings share
an instance; and every commanded removal records its op **before** touching the pod, so a read that
finds the pod gone necessarily ran *after* the op write that must veto it. (The same discipline,
for the same reason, as ``PodAliveObserver._stamp``.)

**The cost, stated.** The read runs on the watch thread, bounded by
``IMPERATIVE_REQUEST_TIMEOUT_SECONDS`` (k8s.py). Worst case — a resync-replay walking every cached
env-id — it is one read per env that has genuinely just lost its pod (marker present, error-free,
cache showing no alive pod), plus the rare lossy-cache blip; the error latch then stops any repeat.
At homelab scale that is a handful of reads, and an apiserver slow enough to matter has already
broken the watch itself, which the crash-only watchdog polices.

**Blast radius.** The composed hook is not a pod-delete hook: it fires for every pod **and service**
event, and from the resync-replay for every cached env-id on each stream reconnect (the routine
300 s server timeout of *both* streams). So the detector runs at moments when no pod event happened
at all — which is exactly what gives a departure lost in a stream gap a second chance. **Port-less
envs** (no Service) are the exception: they drop out of ``LiveCache.env_ids()`` once their pod is
gone, so the replay never revisits them, and for them the recovery pass is the only backstop.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kubecoder_contracts import ErrorInfo, ProblemType

from .env_gate import JobKind
from .k8s import K8sClient
from .live import LiveCache, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, MetadataStore
from .pod_alive import pod_now

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# The two verdicts of the confirming read that ARE an uncommanded departure. ``alive`` is a healthy
# (or freshly recreated) pod; ``failed`` is a corpse, which the failed-pod recorder owns — its
# ``error`` status still derives purely from the phase (status.py), exactly as it always has.
_DEPARTED = frozenset({PodLiveness.terminating, PodLiveness.absent})


def departure_error(time: datetime) -> ErrorInfo:
    """The honest error text — **one** definition, reused wherever a departure is recorded (the
    recovery pass records the same incident when a stream gap swallowed the pod's events).

    It is what the operator actually reads: the detail becomes the env's ``status_reason``
    (store.py) and the body of the bot's error card. So it says what happened — the pod went away
    **without KubeCoder stopping it** — and what to do about it. It claims **no** controller
    restart (there was none) and does **not** suggest the pod was never created (it was: the marker
    proves the controller saw it alive under this very op)."""
    return ErrorInfo(
        type=str(ProblemType.internal),
        title="the environment's pod went away",
        detail=(
            "the environment's pod was removed without KubeCoder stopping it — evicted by "
            "Kubernetes (node pressure, a drain) or deleted directly. The environment is down "
            "and will not come back on its own; Start it to bring it back up."
        ),
        time=time,
    )


def _suspect(meta: EnvMetadata) -> bool:
    """The record permits a departure verdict: it is under a bring-up op, carries no error yet (the
    latch), and **holds the marker** — the controller observed this env's pod alive under this very
    op, so a pod-less env now is a pod that *went away*, not one that never existed."""
    return (
        meta.op in BRINGUP_OPS and meta.last_error is None and meta.pod_alive_at is not None
    )


class DepartureDetector:
    """Records an honest ``error`` on an env whose pod departed uncommanded.

    Wired into the composed watch change hook, **ahead of the reconciler** in both composition
    roots — which is what makes the transition ``running → error`` in one step instead of ``running
    → starting → error``: the reconcile that follows re-derives the status with the error already
    recorded, and a recorded error wins over the pod (status.py), so the flicker cannot happen even
    while the terminating pod is still present."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        k8s: K8sClient,
        env_service: EnvironmentService,
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._k8s = k8s
        # The read-only in-flight query only (gate 3) — the detector never drives a lifecycle op.
        self._env_service = env_service

    def check(self, env_id: str) -> None:
        """Record the departure error if ``env_id``'s pod is gone or dying under a bring-up that
        had already seen it alive. A no-op otherwise.

        Never raises: it runs on the watch thread, where one env's failure — a store error, an
        apiserver blip on the confirming read — must not take the caller down. A failed
        confirmation records nothing; the next hook entry retries."""
        # Gate 1 — the cache (free). A healthy running env stops here on every event.
        if pod_liveness(self._cache.get_pod(env_id)) is PodLiveness.alive:
            return
        try:
            self._check(env_id)
        except Exception:  # noqa: BLE001 — one env's check must never break the watch hook
            logger.exception("departure check failed for env %s", env_id)

    def _check(self, env_id: str) -> None:
        # Gate 2 — the record (one lock-free read: op, error and marker together). THE invariant's
        # gate, and it comes BEFORE the read: an unmarked env never reaches the apiserver.
        meta = self._meta.read(env_id)
        if meta is None:
            return  # the env folder raced away under a delete — a no-op, not a crash
        if not _suspect(meta):
            return
        # The op INSTANCE the verdict is about to be gathered under (``EnvMetadata.op_instance``).
        # Carried across the read for the same reason the marker's stamp carries it: the record is
        # mutable for the whole round trip, and the op's *value* is not enough to detect that it
        # moved — a Retry returns it to ``start``.
        observed_under = meta.op_instance
        alive_at = meta.pod_alive_at
        # Gate 3 — the job slot. Defence-in-depth everywhere except create_pod's [delete →
        # recreate] of a dead pod, which runs inside ``gate.job`` and is suppressed by this gate
        # alone. Keep it; do not weaken it — but never rest a suppression argument on it (a merely
        # queued bring-up holds no slot).
        #
        # ``in_flight`` alone is only a *point-in-time* answer, and this decision is not a point —
        # it spans the apiserver read below. So the job EPOCH is captured too and re-checked at the
        # write: a bring-up that starts, deletes the dead pod, recreates it and finishes, all inside
        # our read, would otherwise leave ``in_flight`` reading ``None`` on both sides of its own
        # window, as if it had never run. The epoch is what makes the slot's suppression a fact at
        # the moment of *writing* rather than at the moment of asking.
        #
        # THE ORDER OF THESE TWO READS IS THE MECHANISM, and it must stay this way. ``job()`` bumps
        # the epoch on the worker thread as it acquires the slot, so a bring-up that acquires
        # *between* the two reads would bump the epoch BEFORE a later baseline read — folding its
        # own bump into the baseline, and so making itself invisible to the write half, which then
        # sees an epoch that "never moved". Baseline first, and the two reads are exhaustive:
        #   - a job holding the slot BEFORE the baseline and still holding it → ``in_flight``
        #     reports it here, and we return;
        #   - a job that acquires the slot AT OR AFTER the baseline → its bump lands above the
        #     baseline, so the write half sees the epoch move and declines — whether it is still
        #     running by then or has already come and gone.
        # (So the write half need not re-ask ``in_flight``: a job running at write time either was
        # running here — and we returned — or started after the baseline and moved the epoch.)
        ran_jobs = self._env_service.job_epoch(env_id)
        if self._env_service.job_in_flight(env_id) is JobKind.bringup:
            return
        # Gate 4 — the confirming read (authoritative, rare). The cache is lossy; only the
        # apiserver can say whether the pod is alive *now*. Taken deliberately OUTSIDE the store
        # lock (the lock is held across the store's own file IO and nothing else — the §6.6
        # lock-ordering rule), which is exactly why the write half below has to re-validate.
        liveness = pod_now(self._k8s, env_id)
        if liveness not in _DEPARTED:
            return

        # The write half, as ONE unit against the record: re-read inside the store's per-env lock
        # and record only if the record is STILL the one this verdict is about — same op instance,
        # still marked, still error-free. Everything between gate 2 and here ran unsynchronised, and
        # the gap contains a *network round trip*: the API thread can Stop/Kill/Delete the env, and
        # the operator can Retry it, at any instant inside it.
        #
        # This is what makes the suppression hold ACROSS THREADS rather than merely in event order.
        # Both racing shapes are closed by the same check, and neither is closed without it:
        #   - a commanded removal (stop/kill/delete) records its op FIRST and only then touches the
        #     pod — so a read that finds the pod gone necessarily ran after ``set_op`` landed, and
        #     the re-read sees the new op (and the cleared marker). Without this, a routine Stop
        #     latches a durable "your pod was evicted" error on a healthy, successfully stopped env.
        #   - a Retry that lands mid-read clears the marker, recreates the pod and has it re-stamped
        #     — so every *value* gate is satisfied again and a value-only re-check would happily
        #     record a departure on an env that is running RIGHT NOW. The op instance is what
        #     declines it: this verdict is about the OLD pod, under the OLD bring-up.
        #   - a bring-up that RUNS under the read — the one case where the op instance does NOT move
        #     (a re-drive against a still-alive pod legitimately re-stamps the marker under the same
        #     op, INVARIANT.md §"The case this does not cover") and where create_pod's [delete →
        #     recreate] of a dead pod makes the read's "absent" a lie by the time it lands. The
        #     job epoch declines it. Nothing else here can: the record is untouched, so every
        #     record gate still reads exactly as it did.
        # A ``set_op`` that lands after this write is serialised behind the lock; the error it
        # finds is the operator's to clear (a successful bring-up clears it —
        # ``_clear_error_on_success``).
        #
        # The gate query under the store lock is safe by construction: the gate's short lock is a
        # LEAF (env_gate.py holds it across nothing at all), so store → gate cannot cycle. The §6.6
        # ban is on the other direction — never a store write, a reconcile or any k8s/IO under the
        # GATE's lock — and it is untouched here.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return
            if (
                not _suspect(meta)
                or meta.op_instance != observed_under
                or self._env_service.job_epoch(env_id) != ran_jobs
            ):
                logger.info(
                    "env %s: departure verdict (%s) declined — the world moved under it "
                    "(op=%s, marker=%s, error=%s, jobs=%s→%s)",
                    env_id,
                    liveness,
                    meta.op,
                    meta.pod_alive_at,
                    meta.last_error is not None,
                    ran_jobs,
                    self._env_service.job_epoch(env_id),
                )
                return
            # ``set_error`` takes the env lock itself; it is re-entrant, so it writes straight
            # through the one we are holding — the check and the write are one indivisible unit.
            self._meta.set_error(env_id, departure_error(datetime.now(UTC)))
        # The reconcile that follows in the composed hook then derives ``error`` (a recorded error
        # wins over the pod — so this holds even while the terminating pod is still present) and
        # emits ``environment.error``, which IS the notification.
        logger.warning(
            "env %s: pod departed uncommanded (%s, alive at %s); recording error",
            env_id,
            liveness,
            alive_at,
        )
