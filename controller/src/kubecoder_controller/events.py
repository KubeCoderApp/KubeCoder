"""Surface ② — controller events.

Two collaborators:

- :class:`EventEmitter` — fan-out ``POST`` of each event to every configured callback URL with
  ``Authorization: Bearer <callback-secret>``; at-least-once, retried until delivered — there is no
  attempt limit, so a sink absent for minutes still gets what was emitted while it was gone. What
  bounds it instead is a 200-envelope queue and a 30-minute age limit; an envelope dropped by
  either, or by the ``4xx`` other than ``408``/``429`` that still drops on the first response, is
  covered by the bot's own reconcile via ``GET /environments`` (D024). A background thread drains
  the queue so a slow/failing sink never blocks the watch or the request path. Events are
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
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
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
from .fleet_stream import FleetStreamHub
from .live import LivePod
from .metadata import EnvOp, MetadataStore
from .store import EnvironmentStore

logger = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 60.0
POST_TIMEOUT_SECONDS = 10.0
# Delivery is retried until it lands, so these two — not an attempt count — are what make it
# terminate: the queue holds this many envelopes, flat and ordered (no coalescing, no keying), and
# no envelope is attempted or retried past this age, counted from the moment it was enqueued.
MAX_QUEUED_EVENTS = 200
MAX_AGE_SECONDS = 30 * 60.0
# One line per failing ladder, then one per this many seconds: a node roll is minutes of retrying
# and the controller's log has to stay readable across it.
LOG_INTERVAL_SECONDS = 300.0
# The two 4xx that mean "later" rather than a verdict on the request as posted.
_RETRYABLE_CLIENT_ERRORS = frozenset({408, 429})


class EventEmitter:
    """Queued, retried fan-out of events to the callback sinks (at-least-once).

    Delivery is retried until it lands: a transport failure, a timeout, a ``3xx``, a ``408``/``429``
    or any ``5xx`` keeps the ladder going. The backoff doubles from ``backoff_base`` up to
    ``backoff_cap`` and is held **per callback URL across envelopes**, resetting to the base on a
    successful delivery — a sink that has recovered is not made to climb the outage the previous
    envelope did. The two bounds that terminate it are ``max_queued`` (the oldest envelope is shed
    on overflow) and ``max_age``, which applies to the envelope in flight as well as to those
    waiting.

    ``wait`` waits up to N seconds and returns ``True`` when a stop has been requested, which
    abandons the ladder; ``monotonic`` and ``wait`` are the injection points that make the ladder,
    the age limit and the queue bound drivable without wall-clock waits.
    """

    def __init__(
        self,
        urls: list[str],
        secret: str | None,
        *,
        send: Callable[[str, str, dict[str, str]], int] | None = None,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        backoff_cap: float = BACKOFF_CAP_SECONDS,
        max_queued: int = MAX_QUEUED_EVENTS,
        max_age: float = MAX_AGE_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self._urls = list(urls)
        self._secret = secret
        self._send = send or _httpx_send
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._max_queued = max_queued
        self._max_age = max_age
        self._monotonic = monotonic
        self._stopping = threading.Event()
        self._wait = wait or self._stopping.wait
        self._backoff: dict[str, float] = {}
        self._cond = threading.Condition()
        self._pending: deque[tuple[float, EventEnvelope]] = deque(maxlen=max_queued)
        self._shed_since_log = 0
        self._shed_next_log_at = 0.0
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._urls)

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="event-emitter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Cut short whatever is in flight and return.

        Runs on the event-loop thread in the lifespan teardown, and retry has no attempt limit —
        an in-flight ladder no longer ends by itself — so the stop has to interrupt the backoff
        rather than wait it out. What it cannot interrupt is one in-flight POST
        (``POST_TIMEOUT_SECONDS``); a thread still running after that is reported rather than
        silently abandoned."""
        if self._thread is None:
            return
        self._stopping.set()
        with self._cond:
            self._cond.notify_all()
        self._thread.join(timeout=POST_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            logger.warning(
                "event emitter thread still running after %.0fs; left to the daemon exit",
                POST_TIMEOUT_SECONDS,
            )
        self._thread = None

    def emit(self, envelope: EventEnvelope) -> None:
        """Enqueue an envelope for delivery.

        NEVER blocks and never fails: the caller is :meth:`EventReconciler.reconcile` holding its
        single global lock, where a stall would hold up every env's card rendering and the
        surface-① publish beside it. So the bound sheds at the head — the OLDEST envelope — and a
        producer never waits."""
        if not self.enabled:
            return
        shed: EventEnvelope | None = None
        with self._cond:
            if self._pending and len(self._pending) == self._max_queued:
                shed = self._pending[0][1]
            self._pending.append((self._monotonic(), envelope))
            self._cond.notify()
        if shed is not None:
            self._note_shed(shed)

    def _note_shed(self, dropped: EventEnvelope) -> None:
        self._shed_since_log += 1
        now = self._monotonic()
        if now < self._shed_next_log_at:
            return
        self._shed_next_log_at = now + LOG_INTERVAL_SECONDS
        logger.error(
            "event queue full at %d — shed %d oldest envelope(s), most recently %s",
            self._max_queued,
            self._shed_since_log,
            dropped.id,
        )
        self._shed_since_log = 0

    def _take(self) -> tuple[float, EventEnvelope] | None:
        """Block until an envelope is queued; ``None`` once a stop has been requested."""
        with self._cond:
            while not self._pending and not self._stopping.is_set():
                self._cond.wait()
            if self._stopping.is_set():
                return None
            return self._pending.popleft()

    def _run(self) -> None:
        while self._drain_one():
            pass

    def _drain_one(self) -> bool:
        """Take the next envelope and deliver it; ``False`` once a stop has been requested.

        The age limit is checked here as well as inside the ladder: an envelope that waited out its
        30 minutes behind a stalled sink is dropped without a send, so a queue that drains on the
        sink's return delivers what is still current instead of replaying the outage."""
        item = self._take()
        if item is None:
            return False
        enqueued_at, envelope = item
        age = self._monotonic() - enqueued_at
        if age >= self._max_age:
            logger.error(
                "dropping event %s: queued %.0fs ago, past the %.0fs delivery limit",
                envelope.id,
                age,
                self._max_age,
            )
            return True
        try:
            self.deliver(envelope, enqueued_at)
        except Exception:  # noqa: BLE001 — never let the emitter thread die
            logger.exception("event delivery raised")
        return True

    def deliver(self, envelope: EventEnvelope, enqueued_at: float) -> None:
        """Deliver one envelope to every callback URL, each on its own independent ladder.

        ``enqueued_at`` is the ``monotonic`` reading taken in :meth:`emit`; the age limit runs from
        it, so an envelope that ages out mid-fan-out abandons the URLs behind it too."""
        body = envelope.model_dump_json(by_alias=True)
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["Authorization"] = f"Bearer {self._secret}"
        for url in self._urls:
            if not self._deliver_one(url, body, headers, envelope, enqueued_at):
                return

    def _deliver_one(
        self,
        url: str,
        body: str,
        headers: dict[str, str],
        envelope: EventEnvelope,
        enqueued_at: float,
    ) -> bool:
        """One URL's ladder. ``False`` when the rest of the fan-out is pointless — the envelope
        aged out, or a stop was requested."""
        eid = envelope.id
        attempts = 0
        first_failure_at: float | None = None
        next_log_at = 0.0
        while True:
            age = self._monotonic() - enqueued_at
            if age >= self._max_age:
                logger.error(
                    "dropping event %s → %s after %d attempt(s): queued %.0fs ago, past the "
                    "%.0fs delivery limit",
                    eid,
                    url,
                    attempts,
                    age,
                    self._max_age,
                )
                return False
            attempts += 1
            try:
                status = self._send(url, body, headers)
                if 200 <= status < 300:
                    if first_failure_at is not None:
                        logger.warning(
                            "event %s → %s delivered after %d attempts over %.0fs",
                            eid,
                            url,
                            attempts,
                            self._monotonic() - first_failure_at,
                        )
                    self._backoff[url] = self._backoff_base
                    return True
                if 400 <= status < 500 and status not in _RETRYABLE_CLIENT_ERRORS:
                    logger.error(
                        "dropping event %s → %s: %s — a client error, not retried",
                        eid,
                        url,
                        status,
                    )
                    return True
                reason = f"returned {status}"
            except Exception as exc:  # noqa: BLE001 — a transport failure keeps the ladder
                reason = f"failed: {exc}"
            now = self._monotonic()
            if first_failure_at is None:
                first_failure_at = now
                next_log_at = now + LOG_INTERVAL_SECONDS
                logger.warning("event %s → %s %s — retrying until delivered", eid, url, reason)
            elif now >= next_log_at:
                next_log_at = now + LOG_INTERVAL_SECONDS
                logger.warning(
                    "event %s → %s still undelivered after %d attempts over %.0fs: %s",
                    eid,
                    url,
                    attempts,
                    now - first_failure_at,
                    reason,
                )
            delay = self._backoff.get(url, self._backoff_base)
            self._backoff[url] = min(delay * 2, self._backoff_cap)
            if self._wait(delay):
                logger.warning(
                    "stopping with event %s → %s undelivered after %d attempts", eid, url, attempts
                )
                return False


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
    reason, the single feed of both surface ① state streams: the per-env :class:`EnvStateHub` and
    the fleet-wide :class:`FleetStreamHub`. Every projection this class derives is handed to both,
    and every env it finds gone is forgotten by both."""

    def __init__(
        self,
        store: EnvironmentStore,
        metadata_store: MetadataStore,
        emitter: EventEmitter,
        state_hub: EnvStateHub,
        fleet_hub: FleetStreamHub,
    ) -> None:
        self._store = store
        self._meta = metadata_store
        self._emitter = emitter
        self._state_hub = state_hub
        self._fleet_hub = fleet_hub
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
                # It also seeds the fleet stream's change gate, so the first post-startup reconcile
                # of an env that has not moved pushes nothing to a client attached since.
                self._fleet_hub.publish(env.env_id, env)

    def reconcile(self, env_id: str) -> None:
        """Derive, compare and enqueue as ONE unit under ``_lock``.

        The derive is *inside* the lock deliberately. With it outside, two threads reconciling the
        same env interleave in exactly the wrong order: the one holding the OLDER snapshot enqueues
        after the newer one (``provisioning`` landing on the card after ``ready``) and writes that
        older status/restart/detail state into the ``_last*`` maps, so the controller then stays
        quiet on a card it has just made wrong. :meth:`EventEmitter.emit` never blocks, so holding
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
                self._fleet_hub.forget(env_id)
                return

            # Surface ①'s pushed state (slice 164) rides THIS chokepoint: the hub is handed every
            # projection this method derives and runs its own whole-Environment comparison, so the
            # stream needs no second answer to "did this env change?" and carries fields outside
            # the tracked tuple below. Non-blocking by contract — ``_lock`` is held here. The
            # fleet stream (slice 182) rides the same chokepoint for the same reason, one env's
            # projection at a time.
            self._state_hub.publish(env_id, env)
            self._fleet_hub.publish(env_id, env)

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
            self._fleet_hub.forget(env_id)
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
        """Re-emit a worker ``notification`` forward — onto the fleet stream's notification channel,
        and as the surface-② ``agent.notification`` event. A notification is *not* a status
        transition, so this holds no lock and never reads or writes ``_last`` (unlike
        ``reconcile``/``emit_deleted``).

        It is the one fact no later fetch recovers, which is why that channel is identified and
        replayable where the state frames are neither. The stream frame carries the env-id and the
        message only: a client of that stream holds the env, so the display name is one it already
        has. The surface-② envelope resolves it here from the durable record instead (``None`` when
        unset or when the record can't be read; slice 052)."""
        self._fleet_hub.publish_notification(env_id, message)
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
