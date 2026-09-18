"""``TimerSet`` — the timers the bot holds, and which pushed change is a run ending it announces.

A run's end is a change of ``lastSuccess`` / ``lastFailure`` against what the bot holds
(``api/controller-api.md``, §"The timer channel"); only a ``lastFailure`` change announces, and a
timer the bot first learns of is adopted silently (D225).
"""

from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_bot import render
from kubecoder_bot.render import cb2
from kubecoder_bot.stash import TIMER_STASH
from kubecoder_bot.timers import TimerSet, render_timer_list, timer_row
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


# --- 228: the Timers list's rows and the stash they index --------------------------------------

_NOW = datetime(2026, 9, 19, 0, 30, tzinfo=UTC)
_SOON = datetime(2026, 9, 19, 5, 0, tzinfo=UTC)


def _token(msg: render.RenderedMessage) -> str:
    return msg.buttons[0][0].callback_data.split(":")[1]


def test_the_list_is_sorted_by_next_run_and_stashed_in_that_order() -> None:  # V06
    # Soonest first; a one-off whose occurrence is consumed has no next run and sorts last.
    chat_data: dict = {}
    timers = [
        make_timer("done", next_run_at=None),
        make_timer("later", next_run_at=_LATER),
        make_timer("soon", next_run_at=_SOON),
    ]
    msg = render_timer_list(chat_data, 50, timers, now=_NOW)
    token = _token(msg)
    assert [timer_row(chat_data, 50, token, str(i)) for i in range(3)] == ["soon", "later", "done"]
    assert [b.callback_data for row in msg.buttons[:3] for b in row] == [
        cb2(render.CB_TIMER, token, str(i)) for i in range(3)
    ]


def test_a_re_render_keeps_its_generation_only_while_the_rows_hold_still() -> None:  # D146
    # A frame that moves nothing in the row order keeps the token, so a tap racing it still
    # resolves the row it showed; one that reorders the rows mints a new generation, and a tap on
    # the list it replaced misses instead of resolving its index against the new order.
    chat_data: dict = {}
    first = _token(render_timer_list(chat_data, 50, [make_timer("a")], now=_NOW))
    assert _token(render_timer_list(chat_data, 50, [make_timer("a")], now=_NOW)) == first
    reordered = [make_timer("b", next_run_at=_SOON), make_timer("a", next_run_at=_LATER)]
    second = _token(render_timer_list(chat_data, 50, reordered, now=_NOW))
    assert second != first
    assert timer_row(chat_data, 50, first, "0") is None
    assert timer_row(chat_data, 50, second, "0") == "b"


def test_each_message_keeps_its_own_generation() -> None:  # D146
    # A list re-rendered in one message never re-addresses the rows another message resolves.
    chat_data: dict = {}
    kept = _token(render_timer_list(chat_data, 50, [make_timer("a")], now=_NOW))
    render_timer_list(
        chat_data, 60, [make_timer("b", next_run_at=_SOON), make_timer("a")], now=_NOW
    )
    assert timer_row(chat_data, 50, kept, "0") == "a"
    assert set(chat_data[TIMER_STASH]) == {"50", "60"}


def test_a_row_address_that_does_not_resolve_is_none() -> None:  # D146 bounds check
    chat_data: dict = {}
    token = _token(render_timer_list(chat_data, 50, [make_timer("a")], now=_NOW))
    assert timer_row(chat_data, 50, token, "-1") is None  # never wraps to the last row
    assert timer_row(chat_data, 50, token, "1") is None
    assert timer_row(chat_data, 50, token, "x") is None
    assert timer_row(chat_data, 51, token, "0") is None  # another message's slot
    assert timer_row({}, 50, token, "0") is None  # chat_data lost to a restart
