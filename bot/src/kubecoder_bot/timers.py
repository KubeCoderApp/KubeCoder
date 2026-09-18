"""The timers the bot holds, and which pushed change is a run ending the operator hears about.

The controller pushes every timer of every project on the fleet stream's ``timer`` channel — whole,
latest-wins per timer, seeded on connect with no end marker — and a ``timer-gone`` per deletion
(``api/controller-api.md``, §"The timer channel"). The bot never lists timers itself: what it holds
is what the stream pushed since the connect.

A run's end is a change of ``lastSuccess`` or ``lastFailure`` against what the bot holds, and only
the ``lastFailure`` half announces — a success, a run starting and an occurrence consumed as overlap
say nothing. A timer the bot first learns of is adopted **silently**: its record carries runs that
ended before the bot was reading. That is D225's accepted cost, the one :mod:`kubecoder_bot.fleet`
takes for an environment.
"""

from __future__ import annotations

from kubecoder_contracts import Timer, TimerFailure


class TimerSet:
    """Every timer the stream has pushed since the connect, keyed by timer id."""

    def __init__(self) -> None:
        self._timers: dict[str, Timer] = {}

    def clear(self) -> None:
        """Drop every held timer — run at each connect's seed, before any frame on the new
        connection is read. The stream's timer seed carries no end marker, so this is what drops a
        timer deleted while the stream was down; it also makes every timer the seed pushes a first
        sighting, so a (re)connect announces nothing."""
        self._timers.clear()

    def observe(self, timer: Timer) -> TimerFailure | None:
        """Adopt one pushed timer, REPLACING what was held for it, and answer the failure record a
        run ending in ``lastFailure`` wrote — ``None`` when the frame ended no failed or skipped run
        the bot saw, which includes every first sighting."""
        previous = self._timers.get(timer.timer_id)
        self._timers[timer.timer_id] = timer
        if previous is None or timer.last_failure == previous.last_failure:
            return None
        return timer.last_failure

    def forget(self, timer_id: str) -> None:
        """Drop a deleted timer. One the bot does not hold is nothing to drop."""
        self._timers.pop(timer_id, None)

    def timer(self, timer_id: str) -> Timer | None:
        return self._timers.get(timer_id)

    def timers(self) -> list[Timer]:
        """Every held timer, unordered."""
        return list(self._timers.values())
