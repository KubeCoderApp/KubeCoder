"""The last known session list, made durable (slice 189).

An env's Claude Code session set reaches the controller only while its worker answers: the
worker-status cache entry is evicted the moment the env leaves running-and-reachable, and with
it every worker-derived detail. That is the right answer for the rest of that detail and the
wrong one for the session set — the operator's rule is that the list **lingers**, so a stopped
env still shows the sessions it had and the only way to be rid of a row is to start the env and
end the session.

So the set is written onto the env's own ``metadata.json`` (``EnvMetadata.sessions``) and read
back from there by :meth:`~kubecoder_controller.store.EnvironmentStore.sessions` whenever the
live path cannot answer. This module decides **when** a set is worth a write:

- **A membership change is written now** — a session created, ended or reaped. That is what the
  lingering list is *for*, so it must not wait on a tick.
- **A move within the set is flushed at most every five minutes.** ``title`` and
  ``lastActivityAt`` move on every Claude turn, and every write here is a whole-record
  read-modify-write under the env's own metadata lock — the same lock ``set_op`` takes — so a
  per-turn write would contend with start / stop / rename on every turn to persist data whose
  only reader is a stopped environment's row. The flush is the crash backstop over that.

It is driven from the notification subscriber's ``/status`` re-pull (the one place a fresh set
lands in the cache), run off-thread beside the reconcile and never inside it: the reconciler
holds its own lock across its whole derive, and a metadata *write* taken under that lock closes
an ordering edge ``metadata.py`` keeps open on purpose.
"""

from __future__ import annotations

import logging
import threading

from kubecoder_contracts import SessionMode, SessionState, SessionView

from .metadata import MetadataStore

logger = logging.getLogger(__name__)

# The dirty flush's tick — the operator's five minutes.
TICK = 300.0

# What counts as the session SET: a row's identity minus the two fields a Claude turn moves.
# ``state`` belongs to it — an interactive session that ends leaves a ``stopped`` row behind
# before it is reaped, and that is a membership change by any reader's reckoning.
_Membership = list[tuple[str, SessionState, SessionMode, str]]


def _membership(sessions: list[SessionView]) -> _Membership:
    return [(s.name, s.state, s.mode, s.cwd) for s in sessions]


class SessionLingerService:
    """Persists each env's last known session set onto its durable record.

    One mutex covers both the dirty map and the writes it decides, held across the store's own
    file IO and nothing else. That makes :meth:`record` and :meth:`run_pass` totally ordered
    against each other, so a stale flush can never land behind a fresh membership write. It sits
    ABOVE the metadata env lock and nothing takes it in the other direction — this service is
    called from the notification subscriber and from its own loop, and neither is reachable from
    inside the store.
    """

    def __init__(self, meta: MetadataStore) -> None:
        self._meta = meta
        self._lock = threading.Lock()
        # env-id → the set seen since its last write. Present ⇒ the record is behind on a
        # within-set move only; a membership change is written rather than parked.
        self._dirty: dict[str, list[SessionView]] = {}

    def record(self, env_id: str, sessions: list[SessionView]) -> None:
        """Take a freshly pulled session set. Blocking (disk) — run it off-thread."""
        current = list(sessions)
        with self._lock:
            stored = self._meta.read(env_id)
            if stored is None:
                # No record to hang the list on: the env was torn down under the pull.
                self._dirty.pop(env_id, None)
                return
            if _membership(stored.sessions) != _membership(current):
                self._dirty.pop(env_id, None)
                self._write(env_id, current)
            elif current != list(stored.sessions):
                self._dirty[env_id] = current
            else:
                self._dirty.pop(env_id, None)

    def run_pass(self) -> None:
        """Flush every env whose record is behind on a within-set move. Blocking (disk)."""
        with self._lock:
            dirty = self._dirty
            self._dirty = {}
            for env_id, sessions in dirty.items():
                self._write(env_id, sessions)

    def _write(self, env_id: str, sessions: list[SessionView]) -> None:
        try:
            self._meta.set_sessions(env_id, sessions)
        except KeyError:
            # The env's record went away between the read and the write (a teardown). There is
            # nothing left to linger for.
            logger.debug("env %s: no record to persist the session list onto", env_id)


class SessionLingerLoop:
    """Periodic daemon running :meth:`SessionLingerService.run_pass` (the stuck-env-loop shape):
    a ``_stop`` Event, a daemon thread, a ``_stop.wait(tick)`` loop, and a directly-callable
    ``_tick_once`` for deterministic tests."""

    def __init__(self, service: SessionLingerService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        logger.info("session linger loop starting (tick=%.0fs)", self._tick)
        self._thread = threading.Thread(target=self._loop, name="session-linger", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        logger.info("session linger loop stopping")
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            self._tick_once()

    def _tick_once(self) -> None:
        try:
            self._service.run_pass()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("session linger pass raised")
