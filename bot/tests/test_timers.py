"""``TimerSet`` — the timers the bot holds, and which pushed change is a run ending it announces.

A run's end is a change of ``lastSuccess`` / ``lastFailure`` against what the bot holds
(``api/controller-api.md``, §"The timer channel"); only a ``lastFailure`` change announces, and a
timer the bot first learns of is adopted silently (D225).
"""

from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_bot.timers import TimerSet
from kubecoder_contracts import TimerFailureReason, TimerRunning

from .conftest import make_timer, timer_failure, timer_success

_LATER = datetime(2026, 9, 20, 1, 0, tzinfo=UTC)


def test_a_first_sighting_is_adopted_silently_whatever_its_record() -> None:  # V13
    timers = TimerSet()
    assert timers.observe(make_timer(last_failure=timer_failure())) is None
    assert timers.timer("3f9a1c2e") is not None


def test_a_held_timers_new_failure_is_the_run_end_to_announce() -> None:  # V03
    timers = TimerSet()
    timers.observe(make_timer())
    failure = timer_failure(TimerFailureReason.no_capacity)
    assert timers.observe(make_timer(last_failure=failure)) == failure


def test_a_later_failure_replacing_an_earlier_one_announces() -> None:  # V03
    timers = TimerSet()
    timers.observe(make_timer(last_failure=timer_failure()))
    later = timer_failure(TimerFailureReason.timeout, env_id="e-1", ended_at=_LATER)
    assert timers.observe(make_timer(last_failure=later)) == later


def test_a_frame_leaving_the_failure_as_held_announces_nothing() -> None:  # V13
    # A redelivered frame, and one that moved something else — a run starting, an occurrence
    # consumed — end no run.
    timers = TimerSet()
    failure = timer_failure()
    timers.observe(make_timer(last_failure=failure))
    assert timers.observe(make_timer(last_failure=failure)) is None
    run = TimerRunning(scheduled_for=_LATER, started_at=_LATER, started_environment=False)
    running = make_timer(last_failure=failure).model_copy(update={"running": run})
    assert timers.observe(running) is None


def test_a_success_announces_nothing() -> None:  # V13 — open question 3's ruling
    timers = TimerSet()
    failure = timer_failure()
    timers.observe(make_timer(last_failure=failure))
    assert timers.observe(make_timer(last_failure=failure, last_success=timer_success())) is None


def test_a_frame_carrying_a_success_and_a_new_failure_announces_the_failure() -> None:  # V03
    # The channel coalesces latest-wins, so two runs ending between drains arrive as one frame.
    timers = TimerSet()
    timers.observe(make_timer())
    failure = timer_failure(TimerFailureReason.turn_error, env_id="e-1", ended_at=_LATER)
    frame = make_timer(last_success=timer_success(), last_failure=failure)
    assert timers.observe(frame) == failure


def test_clear_drops_every_timer_and_makes_the_next_sighting_a_first_one() -> None:  # V21
    timers = TimerSet()
    timers.observe(make_timer("a"))
    timers.observe(make_timer("b"))
    timers.clear()
    assert timers.timers() == []
    assert timers.observe(make_timer("a", last_failure=timer_failure())) is None


def test_forget_drops_the_timer_and_an_unknown_id_is_nothing() -> None:  # V13
    timers = TimerSet()
    timers.observe(make_timer("a"))
    timers.forget("a")
    timers.forget("never-held")
    assert timers.timer("a") is None
    assert timers.timers() == []
