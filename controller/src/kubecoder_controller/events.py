"""Surface ② — controller lifecycle events (Phase 3c, R2).

Two collaborators:

- :class:`EventEmitter` — fan-out ``POST`` of each event to every configured callback URL with
  ``Authorization: Bearer <callback-secret>``; at-least-once, retried with backoff, then
  dropped (the bot reconciles via ``GET /environments`` — D024). A background thread drains a
  queue so a slow/failing sink never blocks the watch or the request path. Events are
  idempotent by ``id`` (a uuid) so a redelivery is a no-op for the sink (D025).

- :class:`EventReconciler` — the single chokepoint that turns *status transitions* into
  events. The watch and the lifecycle service both call :meth:`reconcile` after they change an
  env; the reconciler re-derives the env's status, compares it to the last value it emitted
  for that env, and emits the matching event on a change. ``environment.deleted`` is emitted
  directly (the env folder is gone, so it can't be re-derived). On startup the reconciler
  *baselines* current statuses without emitting, so a controller restart doesn't re-announce
  every running env.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from kubecoder_contracts import (
    Environment,
    EnvironmentDeletedData,
    EnvStatus,
    EventEnvelope,
    EventType,
)

from .metadata import EnvOp, MetadataStore
from .store import EnvironmentStore

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 0.5
POST_TIMEOUT_SECONDS = 10.0
_SENTINEL = object()


class EventEmitter:
    """Queued, retried fan-out of events to the callback sinks (best-effort, at-least-once)."""

    def __init__(
        self,
        urls: list[str],
        secret: str | None,
        *,
        send: Callable[[str, str, dict[str, str]], int] | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._urls = list(urls)
        self._secret = secret
        self._send = send or _httpx_send
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._queue: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._urls)

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="event-emitter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread is None:
            return
        self._queue.put(_SENTINEL)
        self._thread.join(timeout=POST_TIMEOUT_SECONDS)
        self._thread = None

    def emit(self, envelope: EventEnvelope) -> None:
        if not self.enabled:
            return
        self._queue.put(envelope)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _SENTINEL:
                return
            try:
                self.deliver(item)
            except Exception:  # noqa: BLE001 — never let the emitter thread die
                logger.exception("event delivery raised")

    def deliver(self, envelope: EventEnvelope) -> None:
        """Deliver one envelope to every callback URL, retrying each independently."""
        body = envelope.model_dump_json(by_alias=True, exclude_none=True)
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["Authorization"] = f"Bearer {self._secret}"
        for url in self._urls:
            self._deliver_one(url, body, headers, envelope)

    def _deliver_one(
        self, url: str, body: str, headers: dict[str, str], envelope: EventEnvelope
    ) -> None:
        eid = envelope.id
        for attempt in range(1, self._max_attempts + 1):
            try:
                status = self._send(url, body, headers)
                if 200 <= status < 300:
                    return
                logger.warning("event %s → %s returned %s (try %d)", eid, url, status, attempt)
            except Exception as exc:  # noqa: BLE001 — transport failure; retry then drop
                logger.warning("event %s → %s failed: %s (try %d)", eid, url, exc, attempt)
            if attempt < self._max_attempts:
                self._sleep(self._backoff_base * (2 ** (attempt - 1)))
        logger.error("dropping event %s → %s after %d tries", eid, url, self._max_attempts)


def _httpx_send(url: str, body: str, headers: dict[str, str]) -> int:
    resp = httpx.post(url, content=body, headers=headers, timeout=POST_TIMEOUT_SECONDS)
    return resp.status_code


class EventReconciler:
    """Turns env status transitions into events; the single emit chokepoint."""

    def __init__(
        self, store: EnvironmentStore, metadata_store: MetadataStore, emitter: EventEmitter
    ) -> None:
        self._store = store
        self._meta = metadata_store
        self._emitter = emitter
        self._last: dict[str, EnvStatus] = {}
        self._lock = threading.Lock()

    def baseline(self) -> None:
        """Record current statuses *without* emitting (post-restart, post-resync)."""
        with self._lock:
            for env in self._store.list():
                self._last[env.env_id] = env.status

    def reconcile(self, env_id: str) -> None:
        env = self._store.get(env_id)
        with self._lock:
            prev = self._last.get(env_id)
            if env is None:
                self._last.pop(env_id, None)
                return
            if env.status == prev:
                return
            self._last[env_id] = env.status
        event_type = self._event_for(env_id, env.status)
        if event_type is not None:
            self._emitter.emit(self._envelope(event_type, env))

    def emit_deleted(self, env_id: str, repo: str) -> None:
        with self._lock:
            self._last.pop(env_id, None)
        self._emitter.emit(
            EventEnvelope(
                id=str(uuid4()),
                type=EventType.deleted,
                time=datetime.now(UTC),
                env_id=env_id,
                data=EnvironmentDeletedData(env_id=env_id, repo=repo),
            )
        )

    def _event_for(self, env_id: str, status: EnvStatus) -> EventType | None:
        if status == EnvStatus.running:
            meta = self._meta.read(env_id)
            # a resume reaching ready is `started`; a first build reaching ready is `ready`
            return EventType.started if meta and meta.op == EnvOp.start else EventType.ready
        if status == EnvStatus.stopped:
            return EventType.stopped
        if status == EnvStatus.error:
            return EventType.error
        if status == EnvStatus.provisioning:
            return EventType.provisioning  # optional/best-effort (the bot already saw the 202)
        return None  # starting / stopping / deleting carry no event

    @staticmethod
    def _envelope(event_type: EventType, env: Environment) -> EventEnvelope:
        return EventEnvelope(
            id=str(uuid4()),
            type=event_type,
            time=datetime.now(UTC),
            env_id=env.env_id,
            data=env,
        )
