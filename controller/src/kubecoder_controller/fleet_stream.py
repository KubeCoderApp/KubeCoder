"""Surface ① — the fleet-wide client stream (slice 182).

:class:`FleetStreamHub` fans the controller's projection of **every** environment out to the named
clients subscribed to it: the whole ``Environment`` as a frame whenever that env's projection
changes, and a ``gone`` frame when an env departs. One subscription carries the whole fleet, so a
client holds one connection however many envs exist.

It sits beside :class:`~kubecoder_controller.env_state_stream.EnvStateHub` rather than replacing it:
that stream is per env, opens with a snapshot and is authorized by the ``read`` self-action, while
this one is fleet-wide, opens with **nothing** and is authorized as the client principal. Both are
fed from :class:`~kubecoder_controller.change_reconciler.ChangeReconciler` — the controller's
single "did this env change?" chokepoint — and neither observes anything itself.

The policies this stream runs under, which are the wire contract's
(``docs/api/controller-api.md``):

- **Nothing on connect.** A subscriber that has just attached is sent no *environment* snapshot;
  the client's own ``GET /environments`` is its reconcile. Subscribing before fetching loses no
  change: frames carry full state and are idempotent, so a frame and a fetch converge in either
  order.
- **Coalescing, latest-wins, per env.** A subscriber holds one pending value per env, not a queue,
  so a client that stops draining is caught up rather than backfilled — which is what keeps
  :meth:`publish` (called under the reconciler's lock) independent of whether anyone is reading.
- **Unidentified, never replayed.** No id on a state frame and no cursor: a client that missed
  frames recovers from the latest state it holds plus its own fetch.

The same subscription carries a second kind of frame under the opposite policy — **notification
frames** (``event: notification``), for the one fact no later fetch recovers: an agent's message to
a human. They are identified, ordered and replayable, held in a bounded in-memory log
(:data:`NOTIFICATION_LOG_LIMIT`) that every subscriber reads from at its own position:

- **The controller holds each client's cursor**, keyed by the client principal's name and persisted
  on the share (:class:`~kubecoder_controller.notification_cursors.NotificationCursorStore`), so a
  notification emitted while a client is restarting is delivered afterwards. Nothing the client
  sends — ``Last-Event-ID`` included — is read as its identity or its position.
- **A connect is never refused over the cursor.** A client with no cursor, a cursor ahead of the log
  (the normal state after a controller restart, since the log resets and the cursor does not) and a
  cursor that has fallen off the bounded log's back all connect and are handed what is still there.
- **The log is in-memory**, so a controller restart loses entries no client had pulled yet — the
  accepted durability boundary of this channel.

A third kind rides the same subscription — **enrollment frames** (``event: enrollment``, slice 187):
a machine holding no credential posted an unauthenticated request for one, and the operator's
approve/deny prompt is what answers it. Its policy is neither of the other two's:

- **Not env-keyed, coalesced by request id.** The announcement is about a client rather than an
  environment, so it holds no slot in the per-env map; each subscriber gets a slot of its own keyed
  by request id, which is what makes the connect seed and a concurrent publish of the same request
  one frame instead of two.
- **Seeded on connect from the pending set** (:attr:`FleetStreamHub.pending_enrollments`) rather
  than replayed from a log. A request is answerable only inside its TTL, so what a subscriber is
  owed on attaching is exactly what is *still* parked — and handing it that is what keeps a bot's
  reconnect from stranding a request the operator would otherwise never see a prompt for.
- **Every subscriber gets every announcement**, and only the bot acts on one. Authorization on
  surface ① is flat, so the frame discloses nothing a subscriber could not already fetch; no
  per-client filtering is built.

A fourth kind rides it too — **session frames** (``event: sessions``, slice 189): an environment's
whole Claude Code session set, both kinds, pushed whenever it changes. It is env-keyed and
coalescing like the state channel, but seeded like the enrollment one:

- **Its own frame, not a field on the projection.** The set moves on every Claude turn while the
  projection does not, so carrying it on ``state`` would re-render every subscriber's env card on a
  turn boundary. Two channels, two change gates, and an env's card still moves only when its
  projection does.
- **Seeded on connect from the last set published per env.** Unlike the state channel there is no
  fetch for a client to reconcile against — the session set has no fleet-wide route — so a
  subscriber that attached and saw no session frame could not tell "no sessions" from "not told
  yet". The seed is taken under the same lock as registration, so a set published concurrently
  overwrites the seeded slot instead of riding a second frame.
- **Whole-set, never a delta**, and an env that departs drops its session slot with its state slot:
  the ``gone`` frame is that env's last word on either channel.

A fifth kind rides it too — **timer frames** (``event: timer`` / ``event: timer-gone``, slice 227):
a timer's whole resource whenever the timer store commits a change to it, and its id once it is
deleted. It is keyed and coalesced per timer id, never replayed, and seeded on connect with every
timer the hub holds, which is the session channel's rule:

- **Fed the whole set on every commit** (:meth:`FleetStreamHub.publish_timers`), under the store's
  lock, so frames follow commit order and a write needs no wiring of its own. The hub's own gate
  picks out the timers that moved, and a timer missing from the set is a departure.
- **A departure drops the timer from the seed** and rides the wire once, as ``timer-gone``.

A sixth kind rides it too — **usage frames** (``event: usage``, slice 251): the Claude
subscription's usage reading, as ``GET /usage`` answers it, whenever the poll's reading changes. It
holds one value rather than one per key:

- **The poll is its feed and its gate** (:class:`~kubecoder_controller.usage.UsagePoller`): it calls
  :meth:`FleetStreamHub.publish_usage` with each reading that changed, so this hub keeps no gate of
  its own for the channel.
- **One latest-wins slot per subscriber**, seeded on connect from the poll's current reading
  (:attr:`FleetStreamHub.current_usage`) under the registration lock, which is what makes the seed
  and a concurrent publish one frame.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence

from kubecoder_contracts import (
    AgentNotification,
    Environment,
    EnvironmentGone,
    EnvironmentSessions,
    PendingClientEnrollment,
    SessionView,
    Timer,
    TimerGone,
    UsageReading,
)

from .client_enrollment import EnrollmentRequest

# The same 20s the per-env stream keepalives at, for the same reason (the pod's nginx read timeout
# on `location /`) — one definition, so the two streams cannot drift apart under one ingress.
from .env_state_stream import KEEPALIVE_SECONDS
from .notification_cursors import NotificationCursorStore

logger = logging.getLogger(__name__)

_KEEPALIVE_FRAME = b": keepalive\n\n"

# How many notifications the log holds. It exists to cover a client's restart window, not to be an
# event store (D024): past this the oldest entries are dropped, and a client whose cursor fell off
# the back is handed what is still there.
NOTIFICATION_LOG_LIMIT = 256


def _state_frame(env: Environment) -> bytes:
    """One SSE frame carrying the whole environment. ``model_dump_json`` emits compact single-line
    JSON, which is what makes a one-``data:``-line frame valid SSE."""
    return b"event: state\ndata: " + env.model_dump_json(by_alias=True).encode() + b"\n\n"


def _gone_frame(env_id: str) -> bytes:
    payload = EnvironmentGone(env_id=env_id).model_dump_json(by_alias=True)
    return b"event: gone\ndata: " + payload.encode() + b"\n\n"


def _sessions_frame(env_id: str, sessions: list[SessionView]) -> bytes:
    """One SSE frame carrying an env's whole Claude Code session set — both kinds, in the order the
    worker listed them."""
    payload = EnvironmentSessions(env_id=env_id, sessions=sessions).model_dump_json(by_alias=True)
    return b"event: sessions\ndata: " + payload.encode() + b"\n\n"


def _timer_frame(timer: Timer) -> bytes:
    """One SSE frame carrying the whole timer, as ``GET /timers/{timerId}`` answers it."""
    return b"event: timer\ndata: " + timer.model_dump_json(by_alias=True).encode() + b"\n\n"


def _timer_gone_frame(timer_id: str) -> bytes:
    payload = TimerGone(timer_id=timer_id).model_dump_json(by_alias=True)
    return b"event: timer-gone\ndata: " + payload.encode() + b"\n\n"


def _usage_frame(reading: UsageReading) -> bytes:
    """One SSE frame carrying the usage reading, as ``GET /usage`` answers it."""
    return b"event: usage\ndata: " + reading.model_dump_json(by_alias=True).encode() + b"\n\n"


def _notification_frame(entry_id: int, note: AgentNotification) -> bytes:
    """The one frame kind carrying an ``id:`` — its position in the log, which is what the
    controller-held cursor records."""
    payload = note.model_dump_json(by_alias=True)
    return (
        b"event: notification\nid: "
        + str(entry_id).encode()
        + b"\ndata: "
        + payload.encode()
        + b"\n\n"
    )


def _enrollment_frame(request: EnrollmentRequest) -> bytes:
    """One SSE frame announcing a parked enrollment request — everything the operator's prompt
    renders, and no credential: the mint happens on approval and its result goes to the asking
    machine's poll."""
    payload = PendingClientEnrollment(
        request_id=request.request_id,
        name=request.name,
        verification_code=request.verification_code,
        replaces_existing=request.replaces_existing,
    ).model_dump_json(by_alias=True)
    return b"event: enrollment\ndata: " + payload.encode() + b"\n\n"


def _no_pending_enrollments() -> Sequence[EnrollmentRequest]:
    """The default :attr:`FleetStreamHub.pending_enrollments` — a hub nobody wired a pending set
    onto seeds a connecting subscriber with nothing."""
    return ()


def _no_usage_reading() -> UsageReading | None:
    """The default :attr:`FleetStreamHub.current_usage` — a hub nobody wired a usage poll onto
    seeds a connecting subscriber with no usage frame."""
    return None


class _Subscriber:
    """One attached client: its per-env coalescing slots, its position in the notification log, and
    the loop-bound event that wakes its generator.

    ``pending`` maps env-id to the value that env's next frame carries — an ``Environment`` for a
    state frame, ``None`` for a departure. It is written by the publishing thread and drained by the
    generator, both under the hub's lock; ``wake`` is an asyncio primitive and is only ever set
    through ``call_soon_threadsafe``.

    Notifications get no slot: they are ordered rather than coalescing, so the subscriber reads the
    hub's shared log from ``cursor`` — the last id it has been sent — and that same field is what is
    persisted under ``client``.

    ``enrollments`` is the third channel's slot, coalescing by request id the way ``pending`` does
    by env-id: an announcement is about a client and carries no env, so it cannot share that map.

    ``sessions`` is the fourth channel's slot. It is env-keyed like ``pending`` and still cannot
    share it: ``pending``'s two values *are* its two meanings — a projection to send, ``None`` for a
    departure — so an env holding a session set and a state change at once needs a slot per channel
    to hold both.

    ``timers`` is the fifth channel's slot, keyed by timer id and read the way ``pending`` is: a
    ``Timer`` to send, ``None`` for a deletion.

    ``usage`` is the sixth channel's one slot: the reading to send, ``None`` when none is pending.
    """

    __slots__ = (
        "client",
        "cursor",
        "enrollments",
        "loop",
        "pending",
        "sessions",
        "timers",
        "usage",
        "wake",
    )

    def __init__(self, loop: asyncio.AbstractEventLoop, client: str, cursor: int) -> None:
        self.loop = loop
        self.client = client
        self.cursor = cursor
        self.pending: dict[str, Environment | None] = {}
        self.enrollments: dict[str, EnrollmentRequest] = {}
        self.sessions: dict[str, list[SessionView]] = {}
        self.timers: dict[str, Timer | None] = {}
        self.usage: UsageReading | None = None
        self.wake = asyncio.Event()


class FleetStreamHub:
    """Fleet-wide fan-out to the client subscribers: the controller's projected environment state,
    and the notification channel that rides the same subscription."""

    def __init__(
        self,
        cursors: NotificationCursorStore,
        *,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
        log_limit: int = NOTIFICATION_LOG_LIMIT,
    ) -> None:
        self._cursors = cursors
        self._keepalive = keepalive_seconds
        self._lock = threading.Lock()
        self._subs: set[_Subscriber] = set()
        # The last projection published per env — the change gate, and what makes a departure for an
        # env this hub never carried a no-op.
        self._last: dict[str, Environment] = {}
        # The last session set published per env — the sessions channel's own change gate, and the
        # connect seed every subscriber is handed. It cannot share ``_last``: that map's presence
        # doubles as "did this hub ever carry this env", which is what makes a departure ride the
        # wire exactly once.
        self._last_sessions: dict[str, list[SessionView]] = {}
        # Every timer as last published, by id — the timer channel's change gate and its connect
        # seed. A timer missing from it has been deleted, or never existed.
        self._last_timers: dict[str, Timer] = {}
        # The notification log and the id it last handed out. Ids are monotonic within THIS process
        # and restart at 1 with it, which is the case a persisted cursor has to degrade through.
        self._log: deque[tuple[int, AgentNotification]] = deque(maxlen=log_limit)
        self._last_id = 0
        # What is parked in the enrollment set right now, wired at composition (context.py,
        # testing.py) because the pending set outranks this hub in construction order. A subscriber
        # attaching is seeded from it, which is the whole of the no-stranding guarantee.
        self.pending_enrollments: Callable[[], Sequence[EnrollmentRequest]] = (
            _no_pending_enrollments
        )
        # The usage poll's current reading, wired at composition like ``pending_enrollments``: the
        # poll holds the reading and this hub seeds from it. Called under this hub's lock, so it
        # must neither block nor take that lock.
        self.current_usage: Callable[[], UsageReading | None] = _no_usage_reading

    # --- the reconciler's side ----------------------------------------------------------

    def publish(self, env_id: str, env: Environment) -> None:
        """Hand one projection to every subscriber, unchanged-suppressed.

        Called with the reconciler's lock held, so it must not block: the slot write is one
        reference per subscriber and the wake is a thread-safe loop callback, both O(1) and
        independent of whether any subscriber is draining."""
        with self._lock:
            if self._last.get(env_id) == env:
                return
            self._last[env_id] = env
            subs = list(self._subs)
            for sub in subs:
                sub.pending[env_id] = env
        for sub in subs:
            self._wake(sub)

    def publish_sessions(self, env_id: str, sessions: Sequence[SessionView]) -> None:
        """Hand one env's whole session set to every subscriber, unchanged-suppressed.

        Called with the reconciler's lock held beside :meth:`publish`, and O(1) in the same way. It
        gates on its own map rather than the projection's, which is what keeps the two channels
        independent: a Claude turn moves the set alone and wakes nobody's env card."""
        listed = list(sessions)
        with self._lock:
            if self._last_sessions.get(env_id) == listed:
                return
            self._last_sessions[env_id] = listed
            subs = list(self._subs)
            for sub in subs:
                sub.sessions[env_id] = listed
        for sub in subs:
            self._wake(sub)

    def forget(self, env_id: str) -> None:
        """The env is gone: drop its last projection and send every subscriber its departure frame.

        Both vanish paths reach here — the reconcile whose projection is gone and the delete path —
        and the second of them to run for one teardown finds nothing left to forget, so a departure
        rides the wire once rather than once per path."""
        with self._lock:
            if self._last.pop(env_id, None) is None:
                return
            # The departure drops the session channel's gate AND any set still parked in a
            # subscriber's slot: the `gone` frame is this env's last word, so a set drained after it
            # would describe an env the client has already dropped.
            self._last_sessions.pop(env_id, None)
            subs = list(self._subs)
            for sub in subs:
                sub.pending[env_id] = None
                sub.sessions.pop(env_id, None)
        for sub in subs:
            self._wake(sub)

    def publish_timers(self, timers: Sequence[Timer]) -> None:
        """Hand the whole timer set to every subscriber: a frame for each timer that is new or
        changed, and a departure for each one the set no longer holds.

        Called by the timer store on every commit with its lock held, so it must not block: it
        writes slots and wakes, as :meth:`publish` does, whether or not anyone is draining."""
        current = {timer.timer_id: timer for timer in timers}
        with self._lock:
            moved: dict[str, Timer | None] = {
                timer_id: timer
                for timer_id, timer in current.items()
                if self._last_timers.get(timer_id) != timer
            }
            moved.update((timer_id, None) for timer_id in self._last_timers.keys() - current.keys())
            if not moved:
                return
            self._last_timers = current
            subs = list(self._subs)
            for sub in subs:
                sub.timers.update(moved)
        for sub in subs:
            self._wake(sub)

    def publish_usage(self, reading: UsageReading) -> None:
        """Hand a changed usage reading to every subscriber's one usage slot, latest-wins.

        The poll calls it with each reading that changed, from the event loop, and it is O(1) per
        subscriber like :meth:`publish`, whether or not anyone is draining."""
        with self._lock:
            subs = list(self._subs)
            for sub in subs:
                sub.usage = reading
        for sub in subs:
            self._wake(sub)

    def publish_notification(self, env_id: str, message: str) -> None:
        """Append one agent notification to the log and wake every subscriber.

        Called from the reconciler's lock-free notification path, and O(1) like :meth:`publish`: the
        entry is appended once and read from the log by each subscriber at its own position, so a
        client that is not draining costs an append and nothing more."""
        with self._lock:
            self._last_id += 1
            self._log.append((self._last_id, AgentNotification(env_id=env_id, message=message)))
            subs = list(self._subs)
        for sub in subs:
            self._wake(sub)

    def publish_enrollment(self, request: EnrollmentRequest) -> None:
        """Announce one parked enrollment request to every subscriber.

        Called from the enrollment route's own thread rather than the reconciler, and O(1) like
        :meth:`publish`: one slot write per subscriber and a thread-safe wake. The slot is keyed by
        request id, so a request the connect seed already put there is sent once.
        """
        with self._lock:
            subs = list(self._subs)
            for sub in subs:
                sub.enrollments[request.request_id] = request
        for sub in subs:
            self._wake(sub)

    # --- the route's side ---------------------------------------------------------------

    async def open(self, client: str) -> AsyncIterator[bytes]:
        """Attach ``client`` as a subscriber and return its SSE byte stream.

        Attaching cannot fail: this stream opens with no *projection* snapshot, so there is no
        projection to pick and no env to be unknown, and the persisted cursor is read for its
        position rather than for permission — every unusable value degrades to the head of the log.
        Registration happens here rather than on the generator's first step, so every projection
        published from the moment the route answers reaches this subscriber."""
        persisted = await asyncio.to_thread(self._cursors.read, client)
        loop = asyncio.get_running_loop()
        with self._lock:
            # `min` is all three degrade cases at once: no cursor and a cursor ahead of the log both
            # land on the head (nothing already logged is owed), and a cursor that fell off the back
            # stays where it is, so the drain hands over whatever the bound left.
            cursor = self._last_id if persisted is None else min(persisted, self._last_id)
            sub = _Subscriber(loop, client, cursor)
            self._subs.add(sub)
            replay = bool(self._log) and self._log[-1][0] > cursor
            # The session, timer and usage seeds ride the registration lock rather than a read
            # after it, so seed and register are one atomic step and a value published concurrently
            # lands in the same slot — latest wins, one frame.
            sub.sessions.update(self._last_sessions)
            sub.timers.update(self._last_timers)
            sub.usage = self.current_usage()
            seeded = bool(sub.sessions or sub.timers) or sub.usage is not None
        # Read AFTER registration, so a request parked between the two reaches this subscriber
        # through its slot as well as through this snapshot — same request id, so one frame.
        seed = self.pending_enrollments()
        if seed:
            with self._lock:
                for request in seed:
                    sub.enrollments[request.request_id] = request
        if replay or seed or seeded:
            # Nothing else will wake this subscriber if no further frame is ever published, and what
            # it missed — or is still owed an answer on — is owed to it now.
            sub.wake.set()
        return self._frames(sub)

    def _detach(self, sub: _Subscriber) -> None:
        with self._lock:
            self._subs.discard(sub)

    async def _frames(self, sub: _Subscriber) -> AsyncIterator[bytes]:
        try:
            while True:
                try:
                    await asyncio.wait_for(sub.wake.wait(), self._keepalive)
                except TimeoutError:
                    yield _KEEPALIVE_FRAME
                    continue
                # Clear BEFORE taking the slots: a publish landing between the two re-sets both, so
                # the next pass sends it instead of losing it.
                sub.wake.clear()
                with self._lock:
                    drained, sub.pending = sub.pending, {}
                    session_sets, sub.sessions = sub.sessions, {}
                    timer_changes, sub.timers = sub.timers, {}
                    announced, sub.enrollments = sub.enrollments, {}
                    usage, sub.usage = sub.usage, None
                    missed = [entry for entry in self._log if entry[0] > sub.cursor]
                if usage is not None:
                    yield _usage_frame(usage)
                for env_id, env in drained.items():
                    yield _state_frame(env) if env is not None else _gone_frame(env_id)
                # After the state channel's, so a projection this pass carries precedes the session
                # set that goes with it. It is a within-drain order and nothing more: the connect
                # seed fills the session slots while the state channel opens with nothing, so a
                # fresh subscriber's first session frames name envs no `state` frame has described
                # — its own `GET /environments` is what describes them.
                for env_id, sessions in session_sets.items():
                    yield _sessions_frame(env_id, sessions)
                for timer_id, timer in timer_changes.items():
                    yield _timer_frame(timer) if timer is not None else _timer_gone_frame(timer_id)
                for request in announced.values():
                    yield _enrollment_frame(request)
                if missed:
                    # The cursor records what this client has been SENT, and it is advanced before
                    # the frames go out: a client that dies mid-flight loses that entry rather than
                    # being handed it twice on reconnect, which is what "delivered exactly once"
                    # means here. The write is off-loop — the drain is on the request's own task.
                    sub.cursor = missed[-1][0]
                    await asyncio.to_thread(self._cursors.record, sub.client, sub.cursor)
                    for entry_id, note in missed:
                        yield _notification_frame(entry_id, note)
        finally:
            self._detach(sub)

    @staticmethod
    def _wake(sub: _Subscriber) -> None:
        # Every publisher goes through `call_soon_threadsafe`, on the loop or off it: the state
        # publishers are watch threads and anyio worker threads, while the notification publisher
        # runs on the loop itself (`ChangeReconciler.publish_agent_notification`), where it is valid
        # too. The loop is another thread's object that can close under a stream outliving the
        # lifespan — which is the RuntimeError.
        if sub.loop.is_closed():
            return
        try:
            sub.loop.call_soon_threadsafe(sub.wake.set)
        except RuntimeError:
            return
