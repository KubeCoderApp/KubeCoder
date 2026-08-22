"""Surface ② — controller events.

Two collaborators:

- :class:`EventEmitter` — fan-out ``POST`` of each event to every configured callback URL with
  ``Authorization: Bearer <callback-secret>``; at-least-once, retried with backoff, then
  dropped (the bot reconciles via ``GET /environments`` — D024), except that a ``4xx`` other
  than ``408``/``429`` is dropped on the first response. A background thread drains a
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
    EnvIssue,
    EnvMode,
    EnvStatus,
    EventEnvelope,
    EventType,
    SessionState,
    SetupStatus,
    TunnelState,
)

from .env_state_stream import EnvStateHub
from .live import LivePod
from .metadata import EnvOp, MetadataStore
from .store import EnvironmentStore

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 0.5
POST_TIMEOUT_SECONDS = 10.0
# The two 4xx that mean "later" rather than a verdict on the request as posted.
_RETRYABLE_CLIENT_ERRORS = frozenset({408, 429})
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
                if 400 <= status < 500 and status not in _RETRYABLE_CLIENT_ERRORS:
                    logger.error(
                        "dropping event %s → %s: %s — a client error, not retried",
                        eid,
                        url,
                        status,
                    )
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

    Taken from the controller's OWN ``LivePod``, not the projected ``Environment``: the projection
    is derived from exactly this pod, and the trigger reads its inputs at the source rather than
    depending on which of them the wire happens to carry.
    """
    if pod is None:
        return (0, None, None)
    return (pod.restart_count, pod.restart_reason, pod.restart_exit_code)


# The projected env-detail fields the detail-re-render trigger compares, in this order: setup,
# setup_running, status_reason, mode, tunnel state, tunnel url, session state, sshd url, issues,
# cleanup_pending.
_EnvDetail = tuple[
    SetupStatus | None,
    bool,
    str | None,
    EnvMode,
    TunnelState,
    str | None,
    SessionState | None,
    str | None,
    list[EnvIssue],
    bool,
]


def _detail_for(env: Environment) -> _EnvDetail:
    """The tracked detail tuple (D166): ONE value-comparison over the projected env-detail fields
    that drive a card re-render — not "the worker-status projection": six members are
    worker-status-derived (setup, setup_running, tunnel state/url, session state, sshd url) and
    project ``None``/inactive/``False`` when the env has no cache entry (``None`` is a valid
    tracked value), while ``status_reason``, ``mode``, ``issues`` and ``cleanup_pending`` are
    pod/metadata-derived.

    ``setup_running`` is tracked in its own right rather than riding the ``setup`` blob beside it:
    a projected env-detail field outside this tuple reaches no consumer at all, and the flag moves
    on cache-entry arrival — a pass on which the blob can still be ``None``.

    ``mode`` is tracked in its own right, not because the recovery entry it derives already moves
    ``issues`` with it: consumers render the mode as a card fact and key their banner off THAT
    field, so a card whose mode moved is a card to re-render.

    The sshd member is its ``url`` and NOT its ``state``, unlike the tunnel's pair above: the url
    is present exactly while the transport is up, which is the only sshd fact a card renders (the
    Open button and the plain-ssh line share it as their gate), while the state alternates
    ``failed``/``starting`` for as long as a crashing sshd's supervisor keeps restarting it — a
    member that would re-render the card every backoff.

    ``issues`` is assembled PROSE: the gate stays quiet across repeat reconciles only because an
    unchanged env re-derives an identical list — live entries carry ``time=None`` and the ordering
    is fixed (CT-34). An entry that ever embedded a count, an age, or any per-read-varying value
    would turn this gate into a spammer."""
    return (
        env.setup,
        env.setup_running,
        env.status_reason,
        env.mode,
        env.capabilities.code_tunnel.state,
        env.capabilities.code_tunnel.url,
        env.capabilities.claude_code.session_state,
        env.capabilities.sshd.url,
        env.issues,
        env.cleanup_pending,
    )


class EventReconciler:
    """Turns env status transitions into events; the single emit chokepoint — and, for the same
    reason, the single feed of surface ①'s pushed env state (:class:`EnvStateHub`)."""

    def __init__(
        self,
        store: EnvironmentStore,
        metadata_store: MetadataStore,
        emitter: EventEmitter,
        state_hub: EnvStateHub,
    ) -> None:
        self._store = store
        self._meta = metadata_store
        self._emitter = emitter
        self._state_hub = state_hub
        self._last: dict[str, EnvStatus] = {}
        # Per-env fingerprint of the last *emitted-or-baselined* involuntary restart (slice
        # 007, #14). Advanced ONLY on an emit (plus the baseline/first-sight seed) so a
        # non-clean fingerprint first seen while the env is not-running stays pending and the
        # later running reconcile still fires exactly once (NEW-1).
        self._last_restart: dict[str, tuple[int, str | None, int | None]] = {}
        # Per-env last *emitted-or-baselined* detail tuple (D166): advanced ONLY on a change
        # (emit OR within-pass suppression), seeded without emitting on baseline + first sight,
        # so any projected env-detail change re-renders the card while a steady-state running
        # env stays quiet.
        self._last_detail: dict[str, _EnvDetail] = {}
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
                self._last_detail[env.env_id] = _detail_for(env)
                # Emit-free for surface ②, but NOT for the pushed state (slice 164): this is the
                # pass that gives a subscriber attached before the watch's first sync its snapshot.
                self._state_hub.publish(env.env_id, env)

    def reconcile(self, env_id: str) -> None:
        """Derive, compare and enqueue as ONE unit under ``_lock``.

        The derive is *inside* the lock deliberately. With it outside, two threads reconciling the
        same env interleave in exactly the wrong order: the one holding the OLDER snapshot enqueues
        after the newer one (``provisioning`` landing on the card after ``ready``) and writes that
        older status/restart/detail state into the ``_last*`` maps, so the controller then stays
        quiet on a card it has just made wrong. Enqueue is a non-blocking ``queue.put``, so holding
        the lock across the emits costs nothing. The unit is atomic against the other holders of
        ``_lock``, not against the watch thread — it writes the live cache without this lock, so
        ``env`` and ``live_pod`` can still straddle a cache update. That skew is bounded and
        self-correcting: the pod update that caused it fires its own ``on_change``, and the next
        reconcile's detail gate emits the corrected projection.

        **Lock ordering — the invariant this rests on.** ``_lock`` sits ABOVE whatever
        :meth:`EnvironmentStore.get` takes: the live cache's lock, and — on the poison-record repair
        branch — the per-env ``MetadataStore`` lock. So this method holds ``_lock`` across a store
        *write*; that repair is the one exempt write, and ``metadata.py`` keeps its reads lock-free
        precisely to keep the edge that narrow. What makes it acyclic is that the edge runs ONE WAY:
        **no caller may hold a metadata env lock across a call into this class that takes
        ``_lock``** — :meth:`reconcile`, :meth:`baseline` and :meth:`emit_deleted` alike, since the
        cycle closes through any of them (each can wait on ``_lock`` while its holder waits on that
        env's metadata lock inside a repair). The three holders of
        ``MetadataStore.locked`` outside the store — ``PodAliveObserver.observe``,
        ``DepartureDetector.check`` and ``UpgradeRollService._record_failure`` — each leave their
        ``with`` block before reconciling. The one call a lock holder does make into this class is
        the quarantine's :meth:`emit_error`, which takes no lock here and reconciles nothing."""
        restart_event: EventEnvelope | None = None
        transition_event: EventEnvelope | None = None
        detail_event: EventEnvelope | None = None
        with self._lock:
            env = self._store.get(env_id)
            live_pod = self._store.live_pod(env_id)
            if env is None:
                self._last.pop(env_id, None)
                self._last_restart.pop(env_id, None)
                self._last_detail.pop(env_id, None)
                self._state_hub.forget(env_id)
                return

            # Surface ①'s pushed state (slice 164) rides THIS chokepoint: the hub is handed every
            # projection this method derives and runs its own whole-Environment comparison, so the
            # stream needs no second answer to "did this env change?" and carries fields outside
            # the tracked tuple below. Non-blocking by contract — ``_lock`` is held here.
            self._state_hub.publish(env_id, env)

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

            # --- detail-re-render trigger (D166): one comparison over the projected env-detail
            # fields, firing even when the status is unchanged (running→running with the tunnel
            # coming up, an advancing setup line or image pull, a fresh issue). Advance
            # _last_detail ONLY on a change.
            detail = _detail_for(env)
            detail_changed = False
            if env_id not in self._last_detail:
                # First sight: the env's first observation is its baseline. Seed, no emit.
                self._last_detail[env_id] = detail
            elif detail != self._last_detail[env_id]:
                self._last_detail[env_id] = detail
                detail_changed = True

            # --- status transition (unchanged semantics).
            prev = self._last.get(env_id)
            if env.status != prev:
                self._last[env_id] = env.status
                transition_event = self._envelope(self._event_for(env_id, env.status), env)

            # The detail envelope is emitted only when NO other envelope was emitted for this env
            # on the pass: every envelope carries the same full Environment, so a second one
            # delivers nothing new — and, carrying a different type, it would overwrite the typed
            # event's header word at the bot. The restart term covers the pass where some OTHER
            # tracked field moved alongside the restart (the tunnel coming up as the pod comes
            # back): without it that pass would fire an `updated` behind the `restarted` and drop
            # the card's "Restarted" word.
            # _last_detail was already advanced above so the next reconcile stays quiet.
            if detail_changed and restart_event is None and transition_event is None:
                detail_event = self._envelope(EventType.updated, env)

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
            if detail_event is not None:
                self._emitter.emit(detail_event)

    def emit_deleted(self, env_id: str, repo: str, name: str | None) -> None:
        # ``name`` is captured at delete-request time and threaded through teardown: by the time
        # this runs the env folder (and its metadata.json) has been rm -rf'd, so it cannot be
        # re-read here (slice 052). ``None`` when the env had no display name set.
        with self._lock:
            self._last.pop(env_id, None)
            self._last_restart.pop(env_id, None)
            self._last_detail.pop(env_id, None)
            self._state_hub.forget(env_id)
        self._emitter.emit(
            EventEnvelope(
                id=str(uuid4()),
                type=EventType.deleted,
                time=datetime.now(UTC),
                env_id=env_id,
                data=EnvironmentDeletedData(env_id=env_id, name=name, repo=repo),
            )
        )

    def emit_error(self, env_id: str) -> None:
        """Emit ``environment.error`` for ``env_id`` outside the status-transition machinery.

        The one caller is the metadata store's poison-record repair (``MetadataStore._quarantine``),
        wired in at the composition roots — a narrow, declared exception to the rule that this class
        is the only thing deciding when an event fires. The repair has to emit for itself: the path
        that most often meets a corrupt record is :meth:`baseline`, which is emit-free by design and
        seeds ``_last`` for every env it walks, so a repair inside it would be silent for the life
        of the process.

        Holds NO lock, like :meth:`emit_agent_notification` — and here that is load-bearing rather
        than merely unnecessary: the repair can fire from a read this reconciler itself takes while
        holding ``_lock`` (``_event_for`` → ``MetadataStore.read``), and ``_lock`` is a plain
        non-reentrant ``threading.Lock``."""
        env = self._store.get(env_id)
        if env is None:
            return  # torn down between the repair and this projection
        self._emitter.emit(self._envelope(EventType.error, env))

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
