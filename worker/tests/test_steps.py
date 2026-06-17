from __future__ import annotations

from kubecoder_worker.steps import (
    PHASE_ERROR,
    PHASE_READY,
    SetupState,
    Step,
    run_setup,
)


def test_all_done_is_ready() -> None:
    state = SetupState(["a", "b"])
    run_setup([Step("a", lambda: None), Step("b", lambda: None)], state)
    report = state.snapshot()
    assert report.ready is True
    assert report.phase == PHASE_READY
    assert [s.status.value for s in report.steps] == ["done", "done"]


def test_disabled_step_is_skipped() -> None:
    state = SetupState(["a", "b"])
    run_setup([Step("a", lambda: None), Step("b", lambda: None, enabled=False)], state)
    report = state.snapshot()
    assert report.ready is True
    assert [s.status.value for s in report.steps] == ["done", "skipped"]


def test_failure_stops_run_and_blocks_readiness() -> None:
    def boom() -> None:
        raise RuntimeError("nope")

    state = SetupState(["a", "b", "c"])
    run_setup([Step("a", lambda: None), Step("b", boom), Step("c", lambda: None)], state)
    report = state.snapshot()

    assert report.ready is False
    assert report.phase == PHASE_ERROR
    statuses = {s.name: s.status.value for s in report.steps}
    assert statuses == {"a": "done", "b": "failed", "c": "pending"}
    failed = next(s for s in report.steps if s.name == "b")
    assert failed.error is not None and "nope" in failed.error
