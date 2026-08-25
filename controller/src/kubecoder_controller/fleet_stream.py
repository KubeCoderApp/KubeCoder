"""Surface ① — the fleet-wide client stream (slice 182).

:class:`FleetStreamHub` fans the controller's projection of **every** environment out to the named
clients subscribed to it: the whole ``Environment`` as a frame whenever that env's projection
changes, and a ``gone`` frame when an env departs. One subscription carries the whole fleet, so a
client holds one connection however many envs exist.

It sits beside :class:`~kubecoder_controller.env_state_stream.EnvStateHub` rather than replacing it:
that stream is per env, opens with a snapshot and is authorized by the ``read`` self-action, while
this one is fleet-wide, opens with **nothing** and is authorized as the client principal. Both are
fed from :class:`~kubecoder_controller.events.EventReconciler` — the controller's single "did this
env change?" chokepoint — and neither observes anything itself.

The policies this stream runs under, which are the wire contract's
(``KubeCoderSpecs/api/controller-api.md``):

- **Nothing on connect.** A subscriber that has just attached is sent no snapshot; the client's own
  ``GET /environments`` is its reconcile. Subscribing before fetching loses no change: frames carry
  full state and are idempotent, so a frame and a fetch converge in either order.
- **Coalescing, latest-wins, per env.** A subscriber holds one pending value per env, not a queue,
  so a client that stops draining is caught up rather than backfilled — which is what keeps
  :meth:`publish` (called under the reconciler's lock) independent of whether anyone is reading.
- **Unidentified, never replayed.** No frame ids and no cursor: a client that missed frames recovers
  from the latest state it holds plus its own fetch.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator

from kubecoder_contracts import Environment, EnvironmentGone

# The same 20s the per-env stream keepalives at, for the same reason (the pod's nginx read timeout
# on `location /`) — one definition, so the two streams cannot drift apart under one ingress.
from .env_state_stream import KEEPALIVE_SECONDS

logger = logging.getLogger(__name__)

_KEEPALIVE_FRAME = b": keepalive\n\n"


def _state_frame(env: Environment) -> bytes:
    """One SSE frame carrying the whole environment. ``model_dump_json`` emits compact single-line
    JSON, which is what makes a one-``data:``-line frame valid SSE."""
    return b"event: state\ndata: " + env.model_dump_json(by_alias=True).encode() + b"\n\n"


def _gone_frame(env_id: str) -> bytes:
    payload = EnvironmentGone(env_id=env_id).model_dump_json(by_alias=True)
    return b"event: gone\ndata: " + payload.encode() + b"\n\n"


class _Subscriber:
    """One attached client: its per-env coalescing slots plus the loop-bound event that wakes its
    generator.

    ``pending`` maps env-id to the value that env's next frame carries — an ``Environment`` for a
    state frame, ``None`` for a departure. It is written by the publishing thread and drained by the
    generator, both under the hub's lock; ``wake`` is an asyncio primitive and is only ever set
    through ``call_soon_threadsafe``.
    """

    __slots__ = ("loop", "pending", "wake")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.pending: dict[str, Environment | None] = {}
        self.wake = asyncio.Event()


class FleetStreamHub:
    """Fleet-wide fan-out of the controller's projected environment state to its client
    subscribers."""

    def __init__(self, *, keepalive_seconds: float = KEEPALIVE_SECONDS) -> None:
        self._keepalive = keepalive_seconds
        self._lock = threading.Lock()
        self._subs: set[_Subscriber] = set()
        # The last projection published per env — the change gate, and what makes a departure for an
        # env this hub never carried a no-op.
        self._last: dict[str, Environment] = {}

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

    def forget(self, env_id: str) -> None:
        """The env is gone: drop its last projection and send every subscriber its departure frame.

        Both vanish paths reach here — the reconcile whose projection is gone and the delete path —
        and the second of them to run for one teardown finds nothing left to forget, so a departure
        rides the wire once rather than once per path."""
        with self._lock:
            if self._last.pop(env_id, None) is None:
                return
            subs = list(self._subs)
            for sub in subs:
                sub.pending[env_id] = None
        for sub in subs:
            self._wake(sub)

    # --- the route's side ---------------------------------------------------------------

    async def open(self) -> AsyncIterator[bytes]:
        """Attach a subscriber and return its SSE byte stream.

        Attaching cannot fail and reads nothing: this stream opens with no snapshot, so there is no
        projection to pick and no env to be unknown. Registration happens here rather than on the
        generator's first step, so every projection published from the moment the route answers
        reaches this subscriber."""
        sub = _Subscriber(asyncio.get_running_loop())
        with self._lock:
            self._subs.add(sub)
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
                for env_id, env in drained.items():
                    yield _state_frame(env) if env is not None else _gone_frame(env_id)
        finally:
            self._detach(sub)

    @staticmethod
    def _wake(sub: _Subscriber) -> None:
        # The publisher is never the loop thread (the reconciler's callers are watch threads and
        # anyio worker threads), and the loop is another thread's object that can close under a
        # stream outliving the lifespan — which is the RuntimeError.
        if sub.loop.is_closed():
            return
        try:
            sub.loop.call_soon_threadsafe(sub.wake.set)
        except RuntimeError:
            return
