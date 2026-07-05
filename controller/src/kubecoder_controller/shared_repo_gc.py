"""Weekly due-based garbage collection of the shared repo clones (slice 058, Task 7, D122).

A shared clone lives at ``<slug>/repos/<repo-slug>`` and is mounted read-write into every env of
the project, so its in-pod auto-gc is disabled at clone time (``gc.auto=0``) to avoid a git gc
running inside an env pod under concurrent multi-env access. The controller instead GCs the shared
clones itself, on a **weekly, due-based** schedule that survives restarts (Q6): a per-clone last-GC
marker (``<clone>/.git/kubecoder-gc-stamp``, an ISO-8601 timestamp) is consulted so frequent deploys
never exceed the weekly cadence — GC runs only when a clone is ``>= WEEK`` since its last GC (or has
no marker yet).

The marker lives inside ``.git`` (out of the operator-visible working tree, invisible to
``git status``, auto-removed when the clone is orphan-cleaned) and stores an explicit timestamp (not
mtime) so the pass is deterministically testable with an injected clock.

:class:`SharedRepoGCService` is the pure pass (clock injected); :class:`SharedRepoGCLoop` is the
periodic daemon + one-shot startup kick, mirroring
:class:`~kubecoder_controller.recovery.RecoveryLoop`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from .gitclient import GitClient
from .storage import StorageManager

logger = logging.getLogger(__name__)

# The per-clone last-GC marker, inside ``.git`` so it is out of the working tree + auto-cleaned.
GC_STAMP_RELPATH = Path(".git") / "kubecoder-gc-stamp"
# A clone is GC-due at least a week since its last GC (Q6). Module-level constant in the style of
# ``recovery.GRACE`` — deliberately not a controller-config field.
WEEK = 7 * 86400.0
# How often the periodic loop wakes; the WEEK due-check gates the actual ``git gc``, so a daily tick
# just re-evaluates due-ness cheaply. Mirrors ``recovery.TICK``'s module-constant shape.
TICK = 86400.0


class SharedRepoGCService:
    """The due-based GC pass over every shared clone (Q6)."""

    def __init__(
        self,
        storage: StorageManager,
        git: GitClient,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._storage = storage
        self._git = git
        # Wall-clock seam (injected for tests): due-ness is ``clock() - marker >= WEEK`` and the
        # marker is written from ``clock()``, both wall-clock datetimes on one timebase.
        self._clock = clock

    def run_gc_pass(self) -> None:
        """GC every due shared clone; skip the rest. One clone's failure never aborts the pass."""
        now = self._clock()
        for clone in self._storage.iter_all_shared_clones():
            try:
                self._gc_one(clone, now)
            except Exception:  # noqa: BLE001 — one clone's failure never aborts the pass
                logger.exception("shared-repo gc failed for %s", clone)

    def _gc_one(self, clone: Path, now: datetime) -> None:
        stamp = clone / GC_STAMP_RELPATH
        if not self._due(stamp, now):
            logger.info("shared-repo gc skip (not due) %s", clone)
            return
        self._git.gc(clone)
        stamp.write_text(now.isoformat(), encoding="utf-8")
        logger.info("shared-repo gc done %s", clone)

    def _due(self, stamp: Path, now: datetime) -> bool:
        if not stamp.is_file():
            return True  # never GC'd → due
        try:
            last = datetime.fromisoformat(stamp.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return True  # unreadable/garbled marker → treat as due (re-stamped after this gc)
        return (now - last).total_seconds() >= WEEK


class SharedRepoGCLoop:
    """Periodic daemon running :meth:`SharedRepoGCService.run_gc_pass` (the recovery-loop shape): a
    ``_stop`` Event, a daemon thread, a ``_stop.wait(tick)`` loop, and a directly-callable
    ``_tick_once`` for deterministic tests. A one-shot startup kick is wired in the app lifespan."""

    def __init__(self, service: SharedRepoGCService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        logger.info("shared-repo gc loop starting (tick=%.0fs, week=%.0fs)", self._tick, WEEK)
        self._thread = threading.Thread(target=self._loop, name="shared-repo-gc", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        logger.info("shared-repo gc loop stopping")
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            self._tick_once()

    def _tick_once(self) -> None:
        try:
            self._service.run_gc_pass()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("shared-repo gc pass raised")
