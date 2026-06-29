"""Tests for claude_session.TurnTracker — the background-task termination
detector that decides when a stream-json `result` is the terminal (idle) event.

Fixtures are abbreviated from real `claude --print --input-format stream-json`
traces (claude 2.1.195): backgrounded work emits `task_started` during a turn
and its terminal `task_notification` in a later (auto-re-invoked) turn, so the
yield-boundary `result` carries outstanding work while the final `result` does
not. An inline sub-agent starts and notifies within the same turn.

Run: `python3 tools/ai_workflow/test_claude_session.py` or via pytest.
"""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "claude_session", Path(__file__).resolve().parent / "claude_session.py"
)
claude_session = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(claude_session)
TurnTracker = claude_session.TurnTracker


def _started(tid):
    return {"type": "system", "subtype": "task_started", "task_id": tid}


def _notif(tid, status="completed"):
    return {"type": "system", "subtype": "task_notification", "task_id": tid, "status": status}


def _result(is_error=False):
    return {"type": "result", "subtype": "success", "is_error": is_error}


def _init():
    return {"type": "system", "subtype": "init", "session_id": "s"}


def _terminal_at(events):
    """Return the 1-based index of the event TurnTracker reports terminal, or
    None if it never does."""
    tracker = TurnTracker()
    for i, ev in enumerate(events, start=1):
        if tracker.observe(ev):
            return i
    return None


def test_no_background_work_first_result_is_terminal():
    # A minor-change one-shot turn: no tasks, single result.
    assert _terminal_at([_init(), _result()]) == 2


def test_inline_subagent_completes_within_turn():
    # Task starts and notifies before the turn's own result → terminal there.
    assert _terminal_at([_init(), _started("a"), _notif("a"), _result()]) == 4


def test_single_background_task_skips_yield_result():
    # The yield result (pending) is NOT terminal; the post-completion one is.
    events = [
        _init(),
        _started("a"),
        _result(),        # yield boundary — pending={a}
        _notif("a"),
        _result(),        # idle — pending=empty
    ]
    assert _terminal_at(events) == 5


def test_three_concurrent_timers_terminal_only_when_all_clear():
    # Mirrors the recorded 3x background-Bash trace (10/20/30s timers).
    events = [
        _init(),
        _started("t10"), _started("t20"), _started("t30"),
        _result(),                  # #1 yield, pending={t10,t20,t30}
        _notif("t10"), _result(),   # #2 yield, pending={t20,t30}
        _notif("t20"), _result(),   # #3 yield, pending={t30}
        _notif("t30"), _result(),   # #4 idle,  pending=empty  <-- terminal
    ]
    assert _terminal_at(events) == 11


def test_errored_result_is_terminal_even_with_pending():
    # An errored turn short-circuits regardless of outstanding work.
    assert _terminal_at([_init(), _started("a"), _result(is_error=True)]) == 3


def test_notification_for_untracked_id_is_ignored():
    # A notification for an id we never saw started must not corrupt accounting.
    events = [_init(), _started("a"), _notif("ghost"), _result(), _notif("a"), _result()]
    assert _terminal_at(events) == 6


if __name__ == "__main__":
    _tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for _fn in _tests:
        _fn()
        print(f"ok  {_fn.__name__}")
    print(f"\n{len(_tests)} passed")
