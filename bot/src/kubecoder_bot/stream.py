"""Surface ① — the bot's long-lived subscription to the controller's fleet stream (slice 182).

The bot is not pushed at: it opens **one** connection to the controller's ``GET /stream`` and keeps
it, folding every frame that arrives into the state :class:`~kubecoder_bot.events.EventRenderer`
holds. Nothing dials the bot — its own HTTP surface is the health probes.

The connect sequence is **subscribe, then fetch**: the seed
(:meth:`~kubecoder_bot.events.EventRenderer.seed`) runs once the stream is open, so a change landing
between the two is not lost — it queues on the open socket and is applied against the baseline the
seed established. A dropped stream repeats that sequence, so the same fetch is what reconciles
whatever moved while the bot was away; nothing is rendered before it, since a bot announcing against
an empty baseline would call the whole fleet new.

Frames are dispatched one at a time on this task, in arrival order, which is the whole ordering
guarantee the renderer needs: a ``state`` frame carries the whole environment and is idempotent, so
a redelivered frame is a no-op and there is nothing to de-duplicate. The bot reads no ``id:`` and
keeps no position — the controller holds each client's notification cursor and replays from it on
connect (``api/controller-api.md``, §``GET /stream``).

Every collaborator is injected (the stream source, ``sleep``, the backoff), so this runs in tests
with no network and no live loop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager

import httpx
from pydantic import ValidationError

from kubecoder_contracts import (
    AgentNotification,
    Environment,
    EnvironmentGone,
    EnvironmentSessions,
    PendingClientEnrollment,
    Timer,
    TimerGone,
)

from .events import EventRenderer

logger = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 30.0
STOP_JOIN_TIMEOUT_SECONDS = 5.0

# A stream source: an async context manager yielding the stream's SSE text lines.
StreamSource = Callable[[], AbstractAsyncContextManager[AsyncIterator[str]]]

# Every frame kind this build understands. The union is declared ONCE and used by both the map and
# :meth:`FleetSubscriber._parse`, so adding a kind widens both at the same keystroke rather than
# leaving one of them quietly claiming the older, narrower set.
Frame = (
    Environment
    | EnvironmentGone
    | EnvironmentSessions
    | AgentNotification
    | PendingClientEnrollment
    | Timer
    | TimerGone
)

# The wire's ``event:`` field → the model its ``data:`` carries.
_FRAME_MODELS: dict[str, type[Frame]] = {
    "state": Environment,
    "gone": EnvironmentGone,
    "sessions": EnvironmentSessions,
    "notification": AgentNotification,
    "enrollment": PendingClientEnrollment,
    "timer": Timer,
    "timer-gone": TimerGone,
}

# Kinds the stream carries that the bot has no use for: dropped unparsed, and without the warning a
# kind this build does not know gets. The controller sends `usage` on every connect and after every
# usage poll.
_IGNORED_KINDS = frozenset({"usage"})


class Backoff:
    """Bounded exponential backoff: doubles from ``base`` to ``cap``, reset to base on a successful
    connect so a healthy reconnect returns to base cadence."""

    def __init__(
        self, base: float = BACKOFF_BASE_SECONDS, cap: float = BACKOFF_CAP_SECONDS
    ) -> None:
        self._base = base
        self._cap = cap
        self._current = base

    def reset(self) -> None:
        self._current = self._base

    def next(self) -> float:
        delay = self._current
        self._current = min(self._current * 2, self._cap)
        return delay


class FleetSubscriber:
    """The bot's subscription to the fleet stream: dial → seed → dispatch → reconnect."""

    def __init__(
        self,
        events: EventRenderer,
        *,
        open_stream: StreamSource,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff: Backoff | None = None,
    ) -> None:
        self._events = events
        self._open_stream = open_stream
        self._sleep = sleep
        self._backoff = backoff or Backoff()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Run the subscription as a task on the lifespan's loop."""
        self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        """Cancel + join the task under a bounded wait, then cancel the repaints it left deferred
        (lifespan shutdown)."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=STOP_JOIN_TIMEOUT_SECONDS
            )
        except TimeoutError:
            logger.warning("the fleet subscription did not stop within the join timeout")
        await self._events.aclose()

    async def run(self) -> None:
        """Consume the stream forever, reconnecting at the backoff cadence, until cancelled."""
        try:
            while True:
                await self._dial_once()
                await self._sleep(self._backoff.next())
        except asyncio.CancelledError:
            logger.info("fleet subscription closed")
            raise

    async def _dial_once(self) -> None:
        """One connect→seed→consume attempt. Every failure is a reconnect: the subscription is the
        bot's only source of change, so nothing here may kill the task."""
        try:
            await self._consume()
            logger.info("fleet stream closed; reconnecting")
        except asyncio.CancelledError:
            raise
        except httpx.ReadTimeout:
            logger.info("fleet stream stalled; reconnecting")
        except httpx.HTTPStatusError as exc:
            logger.warning("fleet stream returned %s; reconnecting", exc.response.status_code)
        except httpx.HTTPError as exc:
            logger.warning("fleet stream transport error: %s; reconnecting", exc)
        except Exception:  # noqa: BLE001 — a failed seed / a bad frame must not end the loop
            logger.exception("fleet subscriber raised; reconnecting")

    async def _consume(self) -> None:
        """Open the stream, seed the fleet, then dispatch frames until EOF / timeout / error."""
        async with self._open_stream() as lines:
            logger.info("fleet subscription established")
            self._backoff.reset()
            # Subscribe, THEN fetch: frames published while the seed is in flight queue on the open
            # stream and are applied after it, in arrival order.
            await self._events.seed()
            name: str | None = None
            data: list[str] = []
            async for line in lines:
                if not line:
                    await self._deliver(name, data)
                    name, data = None, []
                    continue
                if line.startswith(":"):
                    continue  # a comment line — the 20s keepalive
                field, _, value = line.partition(":")
                value = value.removeprefix(" ")
                if field == "event":
                    name = value
                elif field == "data":
                    data.append(value)
                # `id:` is deliberately ignored: the controller holds this client's cursor and
                # replays from it on connect, so the bot keeps no position.
            # A frame the stream cut in half is dropped, never parsed: a complete frame ends with
            # its blank line, and nothing resends it — the reconnect opens with no snapshot. A
            # truncated `state` frame is recovered by the reconnect's own seed fetch; a truncated
            # `notification` is lost, the controller's cursor having advanced as it went out
            # (``api/controller-api.md``, §``GET /stream``).

    async def _deliver(self, name: str | None, data: list[str]) -> None:
        """Hand one complete frame to the renderer. A frame kind this build ignores or does not
        know, and one whose payload does not validate, are skipped without dropping the stream.

        Every member of :data:`Frame` has its **own** branch and the ladder ends without a
        fallthrough: a kind added to :data:`_FRAME_MODELS` without a branch here reaches no handler
        at all, rather than being handed to the last arm's."""
        if name is None or not data:
            return
        frame = self._parse(name, "\n".join(data))
        if frame is None:
            return
        if isinstance(frame, Environment):
            await self._events.handle_state(frame)
        elif isinstance(frame, EnvironmentGone):
            await self._events.handle_gone(frame.env_id)
        elif isinstance(frame, EnvironmentSessions):
            await self._events.handle_sessions(frame)
        elif isinstance(frame, AgentNotification):
            await self._events.handle_notification(frame)
        elif isinstance(frame, PendingClientEnrollment):
            await self._events.handle_enrollment(frame)
        elif isinstance(frame, Timer):
            await self._events.handle_timer(frame)
        elif isinstance(frame, TimerGone):
            await self._events.handle_timer_gone(frame.timer_id)

    @staticmethod
    def _parse(name: str, raw: str) -> Frame | None:
        if name in _IGNORED_KINDS:
            return None
        model = _FRAME_MODELS.get(name)
        if model is None:
            logger.warning("ignoring unknown fleet-stream frame kind %r", name)
            return None
        try:
            return model.model_validate_json(raw)
        except ValidationError:
            logger.warning("skipping malformed %s frame on the fleet stream", name, exc_info=True)
            return None
