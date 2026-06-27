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

from kubecoder_contracts import ErrorInfo, ProblemType

from .events import EventReconciler
from .live import LiveCache
from .metadata import EnvMetadata, EnvOp, MetadataStore

logger = logging.getLogger(__name__)

# How long an env may sit in ``create``/``start`` with no pod and no error before the pass
# treats it as a stuck (interrupted) bring-up — well past a normal in-flight bring-up so a
# legitimate start is never judged stuck (D4). Measured from ``op_set_at`` (D1).
GRACE = 300.0
# How often the periodic loop runs the pass (D4). Module-level constants in the style of
# ``POD_DELETE_WAIT_SECONDS`` — deliberately not controller-config fields.
TICK = 60.0

# The recovered-env operations the pass acts on (a pending bring-up). A stop CAN stick (a pod
# wedged Terminating leaves the env in stopping); that is cleared by the operator-triggered Kill
# escape hatch (slice 051), not by this automatic pass — auto-recovery of a stuck stop is out of
# scope, so the pass deliberately acts only on bring-up ops.
_BRINGUP_OPS = {EnvOp.create, EnvOp.start}


class RecoveryService:
    """The pure recovery pass: detect stuck-in-bring-up envs + record an error (D2/D3)."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        events: EventReconciler,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._events = events
        # Wall-clock seam (injected for tests): the grace compare measures ``clock() -
        # op_set_at``, both wall-clock datetimes, so a persisted anchor and the clock share one
        # timebase (D1). NOT monotonic — that is the watch's staleness seam, a different shape.
        self._clock = clock

    def recover_stuck(self) -> None:
        """Scan every env folder; record an error on each genuinely stuck bring-up.

        Iterates ``list_env_ids()`` (every folder on the share, not only cached envs) because a
        create interrupted before the Service existed is on disk but never seen by the watch
        (D3). Reads pod presence from the live cache. One env's failure never aborts the rest."""
        now = self._clock()
        for env_id in self._meta.list_env_ids():
            try:
                self._recover_one(env_id, now)
            except Exception:  # noqa: BLE001 — one env's failure must not abort the pass
                logger.exception("recovery pass failed for env %s", env_id)

    def _recover_one(self, env_id: str, now: datetime) -> None:
        meta = self._meta.read(env_id)
        if meta is None:
            return  # raced a delete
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
        """A bring-up is stuck iff op is create/start, no recorded error, no live pod, and the
        grace window (measured from ``op_set_at``) has elapsed."""
        return (
            meta.op in _BRINGUP_OPS
            and meta.last_error is None
            and self._cache.get_pod(meta.env_id) is None
            and (now - meta.op_set_at).total_seconds() >= GRACE
        )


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
