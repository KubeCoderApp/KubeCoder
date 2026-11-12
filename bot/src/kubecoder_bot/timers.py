"""The timers the bot holds, and which pushed change is a run ending the operator hears about.

The controller pushes every timer of every project on the fleet stream's ``timer`` channel — whole,
latest-wins per timer, seeded on connect with no end marker — and a ``timer-gone`` per deletion
(``api/controller-api.md``, §"The timer channel"). The bot never lists timers itself: what it holds
is what the stream pushed since the connect.

A run's end is a change of ``lastSuccess`` or ``lastFailure`` against what the bot holds, and only
the ``lastFailure`` half announces — a success, a run starting and an occurrence consumed as overlap
say nothing. A one-off's failure that leaves a retry pending says nothing either: the failure that
puts it in the error state announces, as the one that used its retries up. A change of
``lastForcedStop`` — an environment on the timer's overflow lease stopped at a run's end (slice
240) — announces when the stop ended a session besides the run's own, or its sessions could not be
listed. A timer the bot first learns of is adopted **silently**: its records
carry runs and stops that happened before the bot was reading. That is D225's accepted cost, the one
:mod:`kubecoder_bot.fleet` takes for an environment.

The Timers screens render what this holds, and :func:`render_timer_list` is the one place the list
is rendered and its row order stashed — the handler layer's opening render and the stream's
re-render alike (:mod:`kubecoder_bot.events`).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from kubecoder_contracts import Timer, TimerFailure, TimerForcedStop

from . import render
from .stash import TIMER_STASH, stash_get, stash_put

# The width of a Timers list's generation token — the create picker's and the clients screen's.
_GENTOKEN_BYTES = 4

_NO_NEXT_RUN = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class TimerNews:
    """What one pushed timer frame gives the operator to hear about."""

    failure: TimerFailure | None  # the record a run ending in `lastFailure` wrote
    retries_used_up: bool  # that failure put a one-off in the error state
    forced_stop: TimerForcedStop | None  # a forced stop that ended someone's sessions, or may have


_NO_NEWS = TimerNews(failure=None, retries_used_up=False, forced_stop=None)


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

    def observe(self, timer: Timer) -> TimerNews:
        """Adopt one pushed timer, REPLACING what was held for it, and answer what it announces:
        the failure record a run ending in ``lastFailure`` wrote, and the ``lastForcedStop`` a
        stop wrote that ended a session besides the run's own or could not list them. Neither on a
        first sighting.

        A failure whose frame carries a pending retry (``retryAt``) is not announced; one whose
        frame turns ``inError`` true is announced as the one that used the retries up. The frame
        that carries a new ``lastFailure`` carries the retries as that failure left them
        (``api/controller-api.md``, §"The timer channel")."""
        previous = self._timers.get(timer.timer_id)
        self._timers[timer.timer_id] = timer
        if previous is None:
            return _NO_NEWS
        failure = timer.last_failure
        if failure == previous.last_failure or timer.retry_at is not None:
            failure = None
        stop = timer.last_forced_stop
        if stop == previous.last_forced_stop or stop is None or stop.sessions_ended == []:
            stop = None
        return TimerNews(
            failure=failure,
            retries_used_up=failure is not None and timer.in_error and not previous.in_error,
            forced_stop=stop,
        )

    def forget(self, timer_id: str) -> None:
        """Drop a deleted timer. One the bot does not hold is nothing to drop."""
        self._timers.pop(timer_id, None)

    def timer(self, timer_id: str) -> Timer | None:
        return self._timers.get(timer_id)

    def timers(self) -> list[Timer]:
        """Every held timer, unordered."""
        return list(self._timers.values())


def _by_next_run(timer: Timer) -> tuple:
    """Soonest next run first, a timer with none last; ties by title, then id, so an unchanged set
    renders its rows in an unchanged order."""
    return (
        timer.next_run_at is None,
        timer.next_run_at or _NO_NEXT_RUN,
        timer.title,
        timer.timer_id,
    )


def render_timer_list(
    chat_data: dict, message_id: int, timers: list[Timer], *, now: datetime
) -> render.RenderedMessage:
    """Render the Timers list into ``message_id`` and stash the row order it rendered under that
    message's slot, in one act — a row addresses its timer by index into the list on screen (D146),
    so a re-render that did not re-stash would let a tap resolve a row the operator never saw.

    The slot holds one generation per message: a re-render replaces it, so a tap on a row of the
    list the re-render replaced misses, while the detail open in another message — addressed by
    its own message's slot — is untouched. A re-render whose row order is unchanged keeps the
    generation token, so a tap racing it still resolves the timer its row showed."""
    shown = sorted(timers, key=_by_next_run)
    ids = [timer.timer_id for timer in shown]
    held = stash_get(chat_data, TIMER_STASH, str(message_id))
    token = held[0] if held is not None and held[1] == ids else secrets.token_hex(_GENTOKEN_BYTES)
    stash_put(chat_data, TIMER_STASH, str(message_id), (token, ids))
    return render.timers_view(shown, token=token, now=now)


def timer_row(chat_data: dict, message_id: int, token: str, idx_str: str) -> str | None:
    """The id of the timer a ``<gentoken>:<index>`` row address names, resolved against the list
    the operator saw in ``message_id`` — ``None`` on a miss (a superseded generation, an evicted
    slot, a bot restart) and on an out-of-range index alike. The bounds check is explicit
    (``0 <= i < len``): Python wraps a negative index to the last element."""
    held = stash_get(chat_data, TIMER_STASH, str(message_id))
    if held is None or held[0] != token:
        return None
    ids = held[1]
    try:
        i = int(idx_str)
    except ValueError:
        return None
    return ids[i] if 0 <= i < len(ids) else None
