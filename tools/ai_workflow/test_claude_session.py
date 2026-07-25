"""Tests for claude_session's two termination paths.

`TurnTracker` — the background-task termination detector that decides when a
stream-json `result` is the terminal (idle) event. Fixtures are abbreviated from
real `claude --print --input-format stream-json` traces (claude 2.1.195):
backgrounded work emits `task_started` during a turn and its terminal
`task_notification` in a later (auto-re-invoked) turn, so the yield-boundary
`result` carries outstanding work while the final `result` does not. An inline
sub-agent starts and notifies within the same turn.

`_run` — that the reader actually SEES the terminal event. The tests drive a stub
agent that writes several stream-json lines in one write and then waits on stdin,
which is what a stdin-open claude does at the end of a turn; nothing may be left
buffered across a select() (R-047).

Run: `python3 tools/ai_workflow/test_claude_session.py` or via pytest.
"""

import importlib.util
import json
import subprocess
import sys
import time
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


# ---------------------------------------------------------------------------
# _run() — reading the stream (R-047)
# ---------------------------------------------------------------------------

# A stub agent: emits `payload` verbatim in ONE write, then blocks on stdin until
# the parent closes it — the shape a stdin-open claude has when its turn ends and
# it awaits re-invocation. `tail` runs after the write (e.g. exit instead of wait).
_STUB_AGENT = """\
import sys, time
sys.stdout.write({payload!r})
sys.stdout.flush()
{tail}
"""


def _run_stub(payload, tail="sys.stdin.read()", timeout=10.0):
    """Drive _run() against the stub agent; return (StreamResult, elapsed seconds)."""
    script = _STUB_AGENT.format(payload=payload, tail=tail)
    started = time.monotonic()
    _, result = claude_session._run(
        [sys.executable, "-u", "-c", script], cwd=".", timeout=timeout, prompt="go"
    )
    return result, time.monotonic() - started


def _line(obj):
    return json.dumps(obj) + "\n"


def _final(text="done"):
    return {"type": "result", "subtype": "success", "is_error": False,
            "result": text, "session_id": "s"}


def test_two_events_in_one_chunk_do_not_strand_the_terminal_result():
    # The regression: one read delivers init AND the terminal result. Consuming a
    # single line per select() leaves the result buffered, and the silent child then
    # keeps select() blocked until the timeout expires — a finished run reported as
    # a timeout. Returning at all is the assertion; the clock check pins the intent.
    result, elapsed = _run_stub(_line(_init()) + _line(_final()))
    assert result.session_id == "s"
    assert result.result_text == "done"
    assert elapsed < 5


def test_whole_background_task_trace_in_one_chunk():
    # The same hazard over a full yield-then-resume trace: only the LAST result is
    # terminal, so every earlier line in the chunk has to be seen to reach it.
    payload = "".join(_line(e) for e in [
        _init(),
        _started("a"),
        _result(),        # yield boundary — pending={a}
        _notif("a"),
        _final(),         # idle — terminal
    ])
    result, elapsed = _run_stub(payload)
    assert result.result_text == "done"
    assert elapsed < 5


def test_line_split_across_two_writes_is_reassembled():
    # The other half of owning the buffer: a line arriving in fragments must not be
    # parsed until its newline does.
    whole = _line(_init()) + _line(_final())
    head, tail_bytes = whole[:len(whole) // 2], whole[len(whole) // 2:]
    result, _ = _run_stub(
        head,
        tail=f"time.sleep(0.2)\nsys.stdout.write({tail_bytes!r})\nsys.stdout.flush()\n"
             "sys.stdin.read()",
    )
    assert result.session_id == "s"
    assert result.result_text == "done"


def test_final_line_without_a_newline_is_still_read_at_eof():
    # A crashing agent can die mid-flush; whatever it managed to write still counts.
    result, _ = _run_stub(_line(_init()) + json.dumps(_final()), tail="")
    assert result.result_text == "done"


def test_a_silent_agent_still_times_out():
    # The fix must not cost us the timeout: an agent that says nothing is a hang.
    try:
        _run_stub("", timeout=2.0)
    except subprocess.TimeoutExpired:
        return
    raise AssertionError("a silent agent should raise TimeoutExpired")


if __name__ == "__main__":
    _tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for _fn in _tests:
        _fn()
        print(f"ok  {_fn.__name__}")
    print(f"\n{len(_tests)} passed")
