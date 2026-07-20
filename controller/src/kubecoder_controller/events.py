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
    AgentNotificationData,
    Environment,
    EnvironmentDeletedData,
    EnvStatus,
    EventEnvelope,
    EventType,
    SetupStatus,
)

from .live import LivePod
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
        body = envelope.model_dump_json(by_alias=True)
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


def _restart_fingerprint(pod: LivePod | None) -> tuple[int, str | None, int | None]:
    """The per-env involuntary-restart fingerprint: it advances on a ``restart_count``
    increment or a new reason/exit-code, and is stable across repeat reconciles + resync
    replays of the same state (slice 007, #14).

    Taken from the controller's OWN ``LivePod``, not the projected ``Environment``: slice 103
    retired the ``PodInfo.restart`` advisory the reason used to be read off. The reason now
    reaches consumers only as issue-channel PROSE, which deliberately carries no discriminator
    to branch on — so the trigger reads the structured value at its source instead.
    """
    if pod is None:
        return (0, None, None)
    return (pod.restart_count, pod.restart_reason, pod.restart_exit_code)


def _setup_for(env: Environment) -> SetupStatus | None:
    """The projected ``Environment.setup`` the setup-change trigger tracks. It is derived purely
    from worker-status-cache presence (slice 044) — a stopped/unreachable env has no entry and
    projects ``None`` — not from any status-keyed suppression. ``None`` is a valid tracked value
    (slice 031, #75)."""
    return env.setup


def _status_reason_for(env: Environment) -> str | None:
    """The projected ``Environment.status_reason`` the status_reason-change trigger tracks: the
    curated bring-up phrase / recorded-error detail (slice 044, #13). ``None`` (no rider) is a
    valid tracked value."""
    return env.status_reason


class EventReconciler:
    """Turns env status transitions into events; the single emit chokepoint."""

    def __init__(
        self, store: EnvironmentStore, metadata_store: MetadataStore, emitter: EventEmitter
    ) -> None:
        self._store = store
        self._meta = metadata_store
        self._emitter = emitter
        self._last: dict[str, EnvStatus] = {}
        # Per-env fingerprint of the last *emitted-or-baselined* involuntary restart (slice
        # 007, #14). Advanced ONLY on an emit (plus the baseline/first-sight seed) so a
        # non-clean fingerprint first seen while the env is not-running stays pending and the
        # later running reconcile still fires exactly once (NEW-1).
        self._last_restart: dict[str, tuple[int, str | None, int | None]] = {}
        # Per-env last *emitted-or-baselined* projected setup (slice 031, #75). Mirrors
        # _last_restart: advanced ONLY on a change (emit OR within-pass dedup), seeded without
        # emitting on baseline + first sight, so an advancing setup line re-renders the card
        # while a steady-state running env stays quiet. ``None`` is a valid tracked value.
        self._last_setup: dict[str, SetupStatus | None] = {}
        # Per-env last *emitted-or-baselined* projected status_reason (slice 044, #13). Mirrors
        # _last_setup exactly: a curated bring-up phrase that advances during a long image pull
        # re-renders the card, while a steady state stays quiet. ``None`` is a valid tracked value.
        self._last_status_reason: dict[str, str | None] = {}
        self._lock = threading.Lock()

    def baseline(self) -> None:
        """Record current statuses *and* restart fingerprints *without* emitting (post-restart,
        post-resync). Seeding the restart fingerprint from the *current* value means a prior
        involuntary termination present at startup produces no spurious event (V19)."""
        with self._lock:
            for env in self._store.list():
                self._last[env.env_id] = env.status
                self._last_restart[env.env_id] = _restart_fingerprint(
                    self._store.live_pod(env.env_id)
                )
                self._last_setup[env.env_id] = _setup_for(env)
                self._last_status_reason[env.env_id] = _status_reason_for(env)

    def reconcile(self, env_id: str) -> None:
        env = self._store.get(env_id)
        live_pod = self._store.live_pod(env_id)
        restart_event: EventEnvelope | None = None
        transition_event: EventEnvelope | None = None
        setup_event: EventEnvelope | None = None
        status_reason_event: EventEnvelope | None = None
        with self._lock:
            if env is None:
                self._last.pop(env_id, None)
                self._last_restart.pop(env_id, None)
                self._last_setup.pop(env_id, None)
                self._last_status_reason.pop(env_id, None)
                return

            # --- involuntary-restart trigger (runs every call, independent of the
            # status-equality early return below, because the firing case is running→running).
            fp = _restart_fingerprint(live_pod)
            if env_id not in self._last_restart:
                # First sight of an env (brand-new post-startup, never baselined): the env's
                # first cluster observation is its baseline. Seed, do not emit.
                self._last_restart[env_id] = fp
            elif (
                env.status == EnvStatus.running
                and live_pod is not None
                and live_pod.restart_reason is not None
                and fp != self._last_restart[env_id]
            ):
                # Advance the fingerprint ONLY on emit (NEW-1).
                self._last_restart[env_id] = fp
                restart_event = self._envelope(EventType.restarted, env)

            # --- setup-change trigger (mirrors the restart trigger: fires on a SetupStatus
            # value change even when the status is unchanged, e.g. running→running with an
            # advancing setup line; #75/D097). Advance _last_setup ONLY on a change.
            setup = _setup_for(env)
            setup_changed = False
            if env_id not in self._last_setup:
                # First sight: the env's first observation is its baseline. Seed, no emit.
                self._last_setup[env_id] = setup
            elif setup != self._last_setup[env_id]:
                self._last_setup[env_id] = setup
                setup_changed = True

            # --- status_reason-change trigger (mirrors the setup trigger exactly: fires on a
            # curated-phrase change even when the status is unchanged, e.g. an advancing image
            # pull; slice 044, #13). Advance _last_status_reason ONLY on a change.
            status_reason = _status_reason_for(env)
            status_reason_changed = False
            if env_id not in self._last_status_reason:
                # First sight: the env's first observation is its baseline. Seed, no emit.
                self._last_status_reason[env_id] = status_reason
            elif status_reason != self._last_status_reason[env_id]:
                self._last_status_reason[env_id] = status_reason
                status_reason_changed = True

            # --- status transition (unchanged semantics).
            prev = self._last.get(env_id)
            if env.status != prev:
                self._last[env_id] = env.status
                transition_event = self._envelope(self._event_for(env_id, env.status), env)

            # The status-transition event already carries the fresh setup, so suppress a
            # redundant setup_event on the same pass — but _last_setup was already advanced
            # above so the next reconcile stays quiet (within-pass dedup, R1).
            if setup_changed and transition_event is None:
                setup_event = self._envelope(self._event_for(env_id, env.status), env)

            # A transition OR a setup event already carries the fresh status_reason, so suppress
            # the redundant status_reason_event on the same pass — _last_status_reason was already
            # advanced above so the next reconcile stays quiet (within-pass dedup, mirrors setup).
            if (
                status_reason_changed
                and transition_event is None
                and setup_event is None
            ):
                status_reason_event = self._envelope(self._event_for(env_id, env.status), env)

        if restart_event is not None:
            assert live_pod is not None  # the emit gate above proves it
            logger.info(
                "environment %s restarted: %s (exit %s)",
                env_id,
                live_pod.restart_reason,
                live_pod.restart_exit_code,
            )
            self._emitter.emit(restart_event)
        if transition_event is not None:
            self._emitter.emit(transition_event)
        if setup_event is not None:
            self._emitter.emit(setup_event)
        if status_reason_event is not None:
            self._emitter.emit(status_reason_event)

    def emit_deleted(self, env_id: str, repo: str, name: str | None) -> None:
        # ``name`` is captured at delete-request time and threaded through teardown: by the time
        # this runs the env folder (and its metadata.json) has been rm -rf'd, so it cannot be
        # re-read here (slice 052). ``None`` when the env had no display name set.
        with self._lock:
            self._last.pop(env_id, None)
            self._last_restart.pop(env_id, None)
            self._last_setup.pop(env_id, None)
            self._last_status_reason.pop(env_id, None)
        self._emitter.emit(
            EventEnvelope(
                id=str(uuid4()),
                type=EventType.deleted,
                time=datetime.now(UTC),
                env_id=env_id,
                data=EnvironmentDeletedData(env_id=env_id, name=name, repo=repo),
            )
        )

    def emit_agent_notification(self, env_id: str, message: str) -> None:
        """Re-emit a worker ``notification`` forward as the surface-② ``agent.notification``
        event. A notification is *not* a status transition, so this holds no lock and never
        reads or writes ``_last`` (unlike ``reconcile``/``emit_deleted``).

        The env still exists at notification time, so the display name is resolved here from the
        durable record (``None`` when unset or when the record can't be read; slice 052)."""
        meta = self._meta.read(env_id)
        self._emitter.emit(
            EventEnvelope(
                id=str(uuid4()),
                type=EventType.agent_notification,
                time=datetime.now(UTC),
                env_id=env_id,
                data=AgentNotificationData(
                    env_id=env_id, name=meta.name if meta else None, message=message
                ),
            )
        )

    def _event_for(self, env_id: str, status: EnvStatus) -> EventType:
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
        if status == EnvStatus.stopping:
            return EventType.stopping
        if status == EnvStatus.starting:
            return EventType.starting
        if status == EnvStatus.deleting:
            return EventType.deleting
        raise ValueError(f"no event mapping for status {status!r}")

    @staticmethod
    def _envelope(event_type: EventType, env: Environment) -> EventEnvelope:
        return EventEnvelope(
            id=str(uuid4()),
            type=event_type,
            time=datetime.now(UTC),
            env_id=env.env_id,
            data=env,
        )
