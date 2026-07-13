"""Stuck-environment recovery — a runtime backstop for a bring-up interrupted by a
controller process death (slice 023, #60).

A bring-up runs fire-and-forget on a worker thread (``EnvironmentService._bring_up``): it
applies the ConfigMap/Secret/RBAC/Service then creates the pod. If the process dies between
the object-apply and the pod-create, the env is left with objects applied, **no pod**, and —
because the failure was a process death, not an exception — **no recorded error**. Status is
a pure function of the op + live pod (status.py), so such an env re-derives
``provisioning``/``starting`` forever and nothing ever recovers it.

:class:`RecoveryService` detects that shape and **records an error** (``set_error``) so the
env derives ``error`` and is retained for the operator to Retry (D2 — recovery does *not*
auto-re-drive; the operator's Retry re-runs the existing ``_bring_up``, which the D7/D8
idempotency fixes make safe). :class:`RecoveryLoop` is the periodic daemon that runs the pass
(plus a one-shot startup kick wired in the app lifespan), mirroring the slice-007 watch
watchdog's daemon-thread + injected-clock + ``_stop`` Event shape.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kubecoder_contracts import ErrorInfo, ProblemType

from . import layout
from .env_gate import JobKind
from .events import EventReconciler
from .live import LiveCache
from .metadata import BRINGUP_OPS, EnvMetadata, EnvOp, MetadataStore
from .pod_alive import PodAliveObserver
from .storage import StorageManager

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# How long an env may sit in ``create``/``start`` with no pod and no error before the pass
# treats it as a stuck (interrupted) bring-up — well past a normal in-flight bring-up so a
# legitimate start is never judged stuck (D4). Measured from ``op_set_at`` (D1).
GRACE = 300.0
# How often the periodic loop runs the pass (D4). Module-level constants in the style of
# ``POD_DELETE_WAIT_SECONDS`` — deliberately not controller-config fields.
TICK = 60.0

# The recovered-env operations the pass acts on (a pending bring-up — ``metadata.BRINGUP_OPS``, the
# same set the pod-alive marker is stamped under). A stop CAN stick (a pod wedged Terminating leaves
# the env in stopping); that is cleared by the operator-triggered Kill escape hatch (slice 051), not
# by this automatic pass — auto-recovery of a stuck stop is out of scope, so the pass deliberately
# acts only on bring-up ops.


class RecoveryService:
    """The pure recovery pass: detect stuck-in-bring-up envs + record an error (D2/D3).

    It is also the **pod-alive backfill** (slice 082): it already walks every env folder and reads
    the live cache, and its startup kick runs *after* the watch has warmed that cache — so every
    env whose pod is running right now (including one that has been running since long before the
    marker existed) gets observed and stamped here, on the way past."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        events: EventReconciler,
        storage: StorageManager,
        env_service: EnvironmentService,
        pod_alive: PodAliveObserver,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._events = events
        # The pod-alive marker's second observation point (the watch's change hook is the first).
        self._pod_alive = pod_alive
        # The storage manager drives the orphan-folder sweep's removal (slice 062, D131).
        self._storage = storage
        # The environment service exposes the gate's read-only in-flight query (skip a live
        # bring-up) + the delete-resume action (re-submit an interrupted teardown).
        self._env_service = env_service
        # Wall-clock seam (injected for tests): the grace compare measures ``clock() -
        # op_set_at``, both wall-clock datetimes, so a persisted anchor and the clock share one
        # timebase (D1). NOT monotonic — that is the watch's staleness seam, a different shape.
        self._clock = clock

    def recover_stuck(self) -> None:
        """Scan every env folder; stamp the pod-alive marker on each env whose pod the cache shows
        alive, and record an error on each genuinely stuck bring-up.

        Iterates ``list_env_ids()`` (every folder on the share, not only cached envs) because a
        create interrupted before the Service existed is on disk but never seen by the watch
        (D3). Reads pod presence from the live cache. One env's failure never aborts the rest."""
        now = self._clock()
        for env_id in self._meta.list_env_ids():
            try:
                # The backfill, before the judgement: an env with a live pod is stamped here (the
                # only observation point a never-changing, already-running pod ever reaches — it
                # fires no watch events), and is by definition not stuck.
                self._pod_alive.observe(env_id)
                self._recover_one(env_id, now)
            except Exception:  # noqa: BLE001 — one env's failure must not abort the pass
                logger.exception("recovery pass failed for env %s", env_id)
        self._sweep_orphans(now)

    def _recover_one(self, env_id: str, now: datetime) -> None:
        meta = self._meta.read(env_id)
        if meta is None:
            return  # raced a delete
        if meta.op == EnvOp.delete:
            # An ``op=delete`` on disk is an interrupted teardown (a process death mid-delete — and
            # every deploy restarts the controller): resume it so the objects + LB IP are freed and
            # the folder removed, without operator action (R-004). Idempotent + not grace-gated (an
            # on-disk delete is already interrupted, not in-flight); the in-flight skip lives in
            # ``resume_delete``.
            self._env_service.resume_delete(env_id)
            return
        if not self._is_stuck(meta, now):
            return
        elapsed = (now - meta.op_set_at).total_seconds()
        logger.warning(
            "env %s stuck in bring-up (op=%s, no pod, %.0fs past grace); recording error",
            env_id,
            meta.op,
            elapsed - GRACE,
        )
        self._meta.set_error(
            env_id,
            ErrorInfo(
                # No more specific slug fits a controller-side interrupted bring-up; the title
                # and detail name the cause precisely (D2).
                type=str(ProblemType.internal),
                title="environment bring-up was interrupted",
                detail=(
                    "the controller restarted mid-bring-up: the environment's objects were "
                    "applied but its pod was never created, and the env sat past the recovery "
                    "grace window with no pod and no recorded error. Retry to re-drive it."
                ),
                time=now,
            ),
        )
        self._events.reconcile(env_id)

    def _is_stuck(self, meta: EnvMetadata, now: datetime) -> bool:
        """A bring-up is stuck iff op is create/start, no recorded error, no live pod, the grace
        window (measured from ``op_set_at``) has elapsed, AND no bring-up is actually in flight for
        it. The in-flight guard (RD-2) is *additional* to the 300s grace: a legitimately slow
        (>300s pre-pod) bring-up still holds the job slot, so the gate reports it in-flight and it
        is never flagged ``error`` at the source (R-005)."""
        return (
            meta.op in BRINGUP_OPS
            and meta.last_error is None
            and self._cache.get_pod(meta.env_id) is None
            and (now - meta.op_set_at).total_seconds() >= GRACE
            and self._env_service.job_in_flight(meta.env_id) != JobKind.bringup
        )

    def _sweep_orphans(self, now: datetime) -> None:
        """Reap a nested env subtree ``<slug>/envs/<hash>`` carrying **no** ``metadata.json`` once
        it is older than ``GRACE`` (the backstop for a teardown interrupted after ``metadata.json``
        was removed, R-003/D131). Under the nested layout (D122) the candidate is the env-leaf dir,
        so the env-id is reconstructed via :func:`layout.env_id_from_env_path` (``path.name`` alone
        is only the ``<hash>``); ``remove_env`` then removes exactly ``<slug>/envs/<hash>/``, never
        the ``<slug>/`` parent or its ``repos/`` sibling (an empty ``<slug>/`` shell is left in
        place, Q1b).

        Age is measured off the subtree **directory mtime** — no new tunable (RD-3) — so a
        just-starting create (whose ``metadata.json`` is written before the folder, sub-millisecond
        window) is never reaped, and ``system/`` + a ``repos/`` sibling are excluded by
        ``orphan_env_dirs``. One folder's failure never aborts the sweep; ``remove_env`` raises (not
        silent) so a partial reap is logged."""
        for path in self._meta.orphan_env_dirs():
            try:
                age = now.timestamp() - path.stat().st_mtime
                if age >= GRACE:
                    env_id = layout.env_id_from_env_path(path)
                    self._storage.remove_env(env_id)
                    logger.warning(
                        "swept orphan env folder %s (%.0fs old, no metadata.json)", env_id, age
                    )
            except Exception:  # noqa: BLE001 — one folder's failure never aborts the sweep
                logger.exception("orphan sweep failed for %s", path)


class RecoveryLoop:
    """Periodic daemon running :meth:`RecoveryService.recover_stuck` (slice-007 watch-watchdog
    shape): a ``_stop`` Event, a daemon thread, a ``_stop.wait(tick)`` loop, and a
    directly-callable ``_tick_once`` for deterministic tests."""

    def __init__(self, recovery: RecoveryService, *, tick: float = TICK) -> None:
        self._recovery = recovery
        self._tick = tick
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        logger.info("recovery loop starting (tick=%.0fs, grace=%.0fs)", self._tick, GRACE)
        self._thread = threading.Thread(target=self._loop, name="recovery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        logger.info("recovery loop stopping")
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            self._tick_once()

    def _tick_once(self) -> None:
        try:
            self._recovery.recover_stuck()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("recovery pass raised")
