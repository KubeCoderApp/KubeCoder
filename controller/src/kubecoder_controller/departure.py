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
   defence-in-depth — it is *the* suppressor.
4. **the confirming read** (authoritative, rare) — the pod name is deterministic (it *is* the
   env-id), so one read settles the question: **alive** → do not fire (healthy, or freshly
   recreated — this is what neutralises every lossy-cache shape); **terminating** or **absent** →
   record the departure; **failed** → left alone (the failed-pod recorder owns that outcome); a
   failed/timed-out read → do nothing, because the detector never latches on an unknown.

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
        # Gate 3 — the job slot. Defence-in-depth everywhere except create_pod's [delete →
        # recreate] of a dead pod, which runs inside ``gate.job`` and is suppressed by this gate
        # alone. Keep it; do not weaken it — but never rest a suppression argument on it (a merely
        # queued bring-up holds no slot).
        if self._env_service.job_in_flight(env_id) is JobKind.bringup:
            return
        # Gate 4 — the confirming read (authoritative, rare). The cache is lossy; only the
        # apiserver can say whether the pod is alive *now*.
        liveness = pod_now(self._k8s, env_id)
        if liveness not in _DEPARTED:
            return
        logger.warning(
            "env %s: pod departed uncommanded (%s, alive at %s); recording error",
            env_id,
            liveness,
            meta.pod_alive_at,
        )
        # ``set_error`` takes the env lock itself, so this stays a plain call. The reconcile that
        # follows in the composed hook then derives ``error`` (a recorded error wins over the pod —
        # so this holds even while the terminating pod is still present) and emits
        # ``environment.error``, which IS the notification.
        self._meta.set_error(env_id, departure_error(datetime.now(UTC)))
