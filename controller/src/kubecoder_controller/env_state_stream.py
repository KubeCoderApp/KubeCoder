"""Surface ① — the per-env pushed environment state (slice 164).

:class:`EnvStateHub` fans the controller's projected ``Environment`` out to the in-pod clients
subscribed to one env's stream: a snapshot on connect, then the whole state again on every change.
It is fed from :class:`~kubecoder_controller.change_reconciler.ChangeReconciler` — the controller's
single "this env changed" chokepoint — and observes nothing itself, so there is no second answer to
"did it change?". Its own gate is a comparison over the WHOLE ``Environment`` it was handed (D166),
so every projected field moves a frame without a second detection path — and the fleet-wide hub runs
the identical gate.

Each subscriber holds a **coalescing slot**, not a queue: a publish overwrites whatever that
subscriber has not sent yet. Every frame carries the full state, so latest-wins drops no
information — and the fan-out stays a bounded number of reference assignments plus one loop
callback, which is what keeps a client that stops draining from stalling the reconciler (whose lock
is held across :meth:`EnvStateHub.publish`).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Callable

import anyio.to_thread

from kubecoder_contracts import Environment

logger = logging.getLogger(__name__)

# The stream's own keepalive. The pod's nginx caps `location /` at a 660s read timeout
# (docs/platform/controller-ingress.md), so an otherwise-idle stream must write inside that window;
# 20s matches the worker's SSE channels, the interval the in-pod reader already treats as a healthy
# idle stream rather than a drop.
KEEPALIVE_SECONDS = 20.0

_KEEPALIVE_FRAME = b": keepalive\n\n"


def _frame(env: Environment) -> bytes:
    """One SSE frame carrying the whole environment. ``model_dump_json`` emits compact single-line
    JSON, which is what makes a one-``data:``-line frame valid SSE."""
    return b"data: " + env.model_dump_json(by_alias=True).encode() + b"\n\n"


class _Subscriber:
    """One attached client: its coalescing slot plus the loop-bound event that wakes its generator.

    ``pending`` is written by the publishing thread and read by the generator, both under the hub's
    lock; ``wake`` is an asyncio primitive and is only ever set through ``call_soon_threadsafe``.
    """

    __slots__ = ("env_id", "loop", "pending", "wake")

    def __init__(self, env_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.env_id = env_id
        self.loop = loop
        self.pending: Environment | None = None
        self.wake = asyncio.Event()


class EnvStateHub:
    """Per-env fan-out of the controller's projected environment state to its in-pod subscribers."""

    def __init__(
        self,
        project: Callable[[str], Environment | None],
        *,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
    ) -> None:
        self._project = project
        self._keepalive = keepalive_seconds
        self._lock = threading.Lock()
        self._subs: dict[str, set[_Subscriber]] = {}
        # The last projection published per env — the connect snapshot in the steady state, and the
        # value the change gate compares against.
        self._last: dict[str, Environment] = {}

    # --- the reconciler's side ----------------------------------------------------------

    def publish(self, env_id: str, env: Environment) -> None:
        """Hand one projection to this env's subscribers, unchanged-suppressed.

        Called with the reconciler's lock held, so it must not block: the slot write is one
        reference per subscriber and the wake is a thread-safe loop callback, both O(1) and
        independent of whether any subscriber is draining."""
        with self._lock:
            if self._last.get(env_id) == env:
                return
            self._last[env_id] = env
            subs = list(self._subs.get(env_id, ()))
            for sub in subs:
                sub.pending = env
        for sub in subs:
            self._wake(sub)

    def forget(self, env_id: str) -> None:
        """Drop the env's last projection — it is gone, so nothing may serve it as a snapshot.
        Subscribers still attached are left to end with their connections."""
        with self._lock:
            self._last.pop(env_id, None)

    # --- the route's side ---------------------------------------------------------------

    async def open(self, env_id: str) -> AsyncIterator[bytes] | None:
        """Attach a subscriber and return its SSE byte stream, or ``None`` for an env the controller
        cannot project — in which case nothing stays registered."""
        sub = _Subscriber(env_id, asyncio.get_running_loop())
        attached = False
        try:
            snapshot = await anyio.to_thread.run_sync(self._attach, sub)
            attached = snapshot is not None
        finally:
            if not attached:
                self._detach(sub)
        if snapshot is None:
            return None
        return self._frames(sub, snapshot)

    def _attach(self, sub: _Subscriber) -> Environment | None:
        """Register the subscriber and pick its connect snapshot.

        Registration and the snapshot choice happen in **one critical section**, so every projection
        published after the snapshot reaches this subscriber and none published before it can arrive
        behind it. That is what makes the snapshot the whole recovery path: there is no event store
        and no replay (D024), so a reconnect re-reads the truth or nothing does.

        The cold path — no projection has reached the hub for this env yet, i.e. before the watch's
        first sync — reads the store **outside** the lock, because ``publish`` runs under the
        reconciler's lock and must never wait on a disk read. A publish that overtakes that read
        wins it: a state difference the read saw first is itself a change, and the reconcile it
        fires has not published yet, so this now-registered subscriber receives it."""
        with self._lock:
            snapshot = self._last.get(sub.env_id)
            if snapshot is not None:
                self._subs.setdefault(sub.env_id, set()).add(sub)
                return snapshot
        read = self._project(sub.env_id)
        with self._lock:
            snapshot = self._last.get(sub.env_id)
            if snapshot is None:
                if read is None:
                    return None
                self._last[sub.env_id] = read
                snapshot = read
            self._subs.setdefault(sub.env_id, set()).add(sub)
            return snapshot

    def _detach(self, sub: _Subscriber) -> None:
        with self._lock:
            subs = self._subs.get(sub.env_id)
            if subs is None:
                return
            subs.discard(sub)
            if not subs:
                del self._subs[sub.env_id]

    async def _frames(self, sub: _Subscriber, snapshot: Environment) -> AsyncIterator[bytes]:
        try:
            yield _frame(snapshot)
            while True:
                try:
                    await asyncio.wait_for(sub.wake.wait(), self._keepalive)
                except TimeoutError:
                    yield _KEEPALIVE_FRAME
                    continue
                # Clear BEFORE taking the slot: a publish landing between the two re-sets both, so
                # the next pass sends it instead of losing it.
                sub.wake.clear()
                with self._lock:
                    env, sub.pending = sub.pending, None
                if env is not None:
                    yield _frame(env)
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
