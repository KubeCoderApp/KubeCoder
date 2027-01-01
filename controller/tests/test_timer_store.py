"""The durable timer store on the share (slice 227) — :class:`TimerStore`.

What the routes make of it is ``test_timers.py``; what the share holds, what survives a new process
and what an unusable file degrades to is here.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from kubecoder_contracts import (
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerJudgedEnvironment,
    TimerLogRecord,
    TimerRunning,
    TimerSuccess,
)
from kubecoder_controller.timer_store import (
    RunLog,
    StoredTimer,
    TimerStore,
    TimerStoreUnreadable,
)

T0 = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)


def _timer(timer_id: str = "0a1b2c3d", **fields: object) -> StoredTimer:
    values: dict[str, object] = {
        "timer_id": timer_id,
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the board.",
        "cron": "0 3 * * *",
        "created_at": T0,
    }
    values.update(fields)
    return StoredTimer.model_validate(values)


def _anything(_timer: StoredTimer) -> bool:
    return True


def test_an_absent_file_is_no_timers(tmp_path: Path) -> None:
    store = TimerStore(tmp_path)
    assert store.list() == ()
    # Beside the notification cursors and the minted client credentials — the share's idiom for
    # durable state too small for a database.
    assert store.path == tmp_path / "system" / "timers.json"
    assert not store.path.exists()


def test_timers_survive_a_new_store_over_the_same_share(tmp_path: Path) -> None:
    # V19: the controller process that created a timer is gone by the time it fires. The run
    # records ride along, whole — including the two fields the refinement added.
    running = TimerRunning(
        scheduled_for=T0,
        started_at=T0,
        env_id="kubecoderapp-kubecoder-a3efb1",
        started_environment=True,
    )
    failure = TimerFailure(
        scheduled_for=T0,
        started_at=T0,
        ended_at=T0,
        outcome=TimerFailureOutcome.skipped,
        reason=TimerFailureReason.in_use,
        judged=[TimerJudgedEnvironment(env_id="kubecoderapp-kubecoder-a3efb1", detail="busy")],
    )
    first = _timer(running=running, last_failure=failure, last_scheduled_for=T0)
    second = _timer("1f2e3d4c", at=T0, cron=None, model="opus", reasoning_effort="high")
    store = TimerStore(tmp_path)
    store.add(first)
    store.add(second)

    reopened = TimerStore(tmp_path)
    assert reopened.list() == (first, second)
    assert reopened.get("1f2e3d4c") == second
    assert reopened.get("ffffffff") is None


def test_records_written_before_the_conversation_id_still_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Slice 237: a record on the share from before `conversationId` existed reads, with no id,
    # and no timer is dropped.
    record = {
        "scheduledFor": "2026-09-18T08:00:00Z",
        "startedAt": "2026-09-18T08:00:00Z",
        "endedAt": "2026-09-18T08:05:00Z",
    }
    entry = {
        "timerId": "0a1b2c3d",
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the board.",
        "cron": "0 3 * * *",
        "createdAt": "2026-09-18T08:00:00Z",
        "lastSuccess": {
            **record,
            "envId": "kubecoderapp-kubecoder-a3efb1",
            "sessionName": "claude",
            "result": "Done.",
        },
        "lastFailure": {
            **record,
            "outcome": "failed",
            "reason": "timeout",
            "envId": "kubecoderapp-kubecoder-a3efb1",
            "sessionName": "claude",
            "result": None,
            "judged": [],
        },
    }
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"timers": [entry]}), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        [timer] = TimerStore(tmp_path).list()

    assert caplog.records == []
    assert timer.last_success is not None
    assert timer.last_failure is not None
    assert (timer.last_success.conversation_id, timer.last_failure.conversation_id) == (None, None)
    assert timer.last_success.result == "Done."


def test_a_run_in_flight_written_before_its_queued_state_still_reads(tmp_path: Path) -> None:
    # Slice 240: a controller rolled mid-run left `running` without `queuedUntil`; it reads as a
    # run not waiting, for the boot pass to record lost.
    entry = {
        "timerId": "0a1b2c3d",
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the board.",
        "cron": "0 3 * * *",
        "createdAt": "2026-09-18T08:00:00Z",
        "running": {
            "scheduledFor": "2026-09-18T08:00:00Z",
            "startedAt": "2026-09-18T08:00:00Z",
            "envId": None,
            "sessionName": None,
            "startedEnvironment": False,
        },
    }
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"timers": [entry]}), encoding="utf-8")

    [timer] = TimerStore(tmp_path).list()

    assert timer.running is not None
    assert timer.running.queued_until is None


def test_a_file_written_before_the_retries_reads_every_timer_with_no_retry_state(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Slice 255 (V12): a one-off that failed under the previous build, and a run it left in
    # flight, read with no retry state — that run as a run now, which begins no retries.
    record = {
        "scheduledFor": "2026-09-18T08:00:00Z",
        "startedAt": "2026-09-18T08:00:00Z",
        "endedAt": "2026-09-18T08:05:00Z",
        "envId": None,
        "sessionName": None,
        "conversationId": None,
    }
    one_off = {
        "timerId": "0a1b2c3d",
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Digest",
        "prompt": "Digest.",
        "at": "2026-09-18T08:00:00Z",
        "cron": None,
        "model": None,
        "reasoningEffort": None,
        "createdAt": "2026-09-18T07:00:00Z",
        "lastScheduledFor": "2026-09-18T08:00:00Z",
        "running": {
            "scheduledFor": "2026-09-18T09:00:00Z",
            "startedAt": "2026-09-18T09:00:00Z",
            "envId": None,
            "sessionName": None,
            "startedEnvironment": False,
            "queuedUntil": None,
        },
        "lastSuccess": None,
        "lastFailure": {
            **record,
            "outcome": "skipped",
            "reason": "in-use",
            "result": None,
            "judged": [],
        },
        "lastForcedStop": None,
    }
    cron = {
        "timerId": "1f2e3d4c",
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the board.",
        "cron": "0 3 * * *",
        "createdAt": "2026-09-18T08:00:00Z",
    }
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"timers": [one_off, cron]}), encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        timers = TimerStore(tmp_path).list()

    assert caplog.records == []
    assert [timer.timer_id for timer in timers] == ["0a1b2c3d", "1f2e3d4c"]
    for timer in timers:
        assert (timer.failed_runs, timer.retry_at, timer.running_scheduled) == (None, None, False)
    assert timers[0].last_failure is not None


class _StoredTimerBeforeRetries(BaseModel):
    """The stored record as the build before slice 255 read it: its fields, and its tolerance of
    an unknown one."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="ignore", frozen=True
    )

    timer_id: str
    repo: str
    title: str
    prompt: str
    at: datetime | None = None
    cron: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    created_at: datetime
    last_scheduled_for: datetime | None = None
    running: TimerRunning | None = None
    last_success: TimerSuccess | None = None
    last_failure: TimerFailure | None = None
    last_forced_stop: TimerForcedStop | None = None


def test_the_retry_state_is_stored_on_the_timer_where_the_previous_build_ignores_it(
    tmp_path: Path,
) -> None:
    # Slice 255 (V12): a pending retry, a retry's run in flight and the error state survive a new
    # store, and each entry still reads as the previous build's record — the retry state sits
    # beside the run records, which refuse an unknown field, never inside one.
    failure = TimerFailure(
        scheduled_for=T0,
        started_at=T0,
        ended_at=T0,
        outcome=TimerFailureOutcome.failed,
        reason=TimerFailureReason.timeout,
    )
    fired = {"cron": None, "at": T0, "last_scheduled_for": T0, "last_failure": failure}
    pending = _timer("0a1b2c3d", **fired, failed_runs=1, retry_at=T0 + timedelta(hours=1))
    in_flight = _timer(
        "1f2e3d4c",
        **fired,
        failed_runs=2,
        running=TimerRunning(scheduled_for=T0, started_at=T0, started_environment=False),
        running_scheduled=True,
    )
    in_error = _timer("2a3b4c5d", **fired, failed_runs=4)
    store = TimerStore(tmp_path)
    for timer in (pending, in_flight, in_error):
        store.add(timer)

    assert TimerStore(tmp_path).list() == (pending, in_flight, in_error)

    entries = json.loads(store.path.read_text(encoding="utf-8"))["timers"]
    assert [(e["failedRuns"], e["retryAt"], e["runningScheduled"]) for e in entries] == [
        (1, "2026-09-18T09:00:00Z", False),
        (2, None, True),
        (4, None, False),
    ]
    before = [_StoredTimerBeforeRetries.model_validate(entry) for entry in entries]
    assert [timer.timer_id for timer in before] == ["0a1b2c3d", "1f2e3d4c", "2a3b4c5d"]
    assert before[1].running == in_flight.running
    assert [timer.last_failure for timer in before] == [failure] * 3


def test_the_file_is_camel_case_under_a_timers_list_and_written_whole(tmp_path: Path) -> None:
    store = TimerStore(tmp_path)
    store.add(_timer())
    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert [entry["timerId"] for entry in data["timers"]] == ["0a1b2c3d"]
    assert data["timers"][0]["createdAt"] == "2026-09-18T08:00:00Z"
    # Nothing a read computes or echoes is stored.
    assert "nextRunAt" not in data["timers"][0]
    assert "timezone" not in data["timers"][0]
    assert "inError" not in data["timers"][0]
    # tmp-then-replace: no temporary is left beside the file.
    assert sorted(p.name for p in store.path.parent.iterdir()) == ["timers.json"]


def test_delete_drops_only_a_timer_in_scope(tmp_path: Path) -> None:
    store = TimerStore(tmp_path)
    store.add(_timer("0a1b2c3d"))
    store.add(_timer("1f2e3d4c"))

    assert store.delete("1f2e3d4c", lambda _t: False) is False
    assert store.delete("ffffffff", _anything) is False
    assert store.delete("1f2e3d4c", _anything) is True

    assert [t.timer_id for t in TimerStore(tmp_path).list()] == ["0a1b2c3d"]


@pytest.mark.parametrize(
    "content",
    [b"{not json", b"\xff\xfe\x00", b'["a list, not an object"]', b'{"timers": {"a": 1}}'],
    ids=["garbage", "undecodable", "not-an-object", "no-timers-list"],
)
def test_an_unreadable_file_reads_as_none_and_refuses_every_write(
    tmp_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    # V19: degraded loudly, never a startup refusal — and never written over, since the set in
    # memory is not the set on disk.
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.timer_store"):
        store = TimerStore(tmp_path)
    assert store.list() == ()
    assert any("timers.json" in r.getMessage() for r in caplog.records)

    with pytest.raises(TimerStoreUnreadable):
        store.add(_timer())
    with pytest.raises(TimerStoreUnreadable):
        store.delete("0a1b2c3d", _anything)
    with pytest.raises(TimerStoreUnreadable):
        store.update("0a1b2c3d", lambda timer: timer)
    assert path.read_bytes() == content


def test_an_entry_that_does_not_read_is_dropped_and_the_rest_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    good = _timer("0a1b2c3d")
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    entries = [
        good.model_dump(mode="json", by_alias=True),
        {"timerId": "1f2e3d4c", "repo": "KubeCoderApp/KubeCoder"},  # no title, prompt, schedule
        {**good.model_dump(mode="json", by_alias=True), "at": "2026-09-20T09:00:00Z"},  # both
        good.model_dump(mode="json", by_alias=True),  # the id again
    ]
    path.write_text(json.dumps({"timers": entries}), encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.timer_store"):
        store = TimerStore(tmp_path)
    assert store.list() == (good,)
    assert len(caplog.records) == 3
    # The set was read, so writes are taken; the dropped entries leave the file with the next one.
    store.add(_timer("2a2a2a2a"))
    assert [t.timer_id for t in TimerStore(tmp_path).list()] == ["0a1b2c3d", "2a2a2a2a"]


@pytest.mark.parametrize(
    "cron",
    ["0 0 31 2 *", "61 * * * *", "H 3 * * *", "0 3 * * * *"],
    ids=["never-fires", "unparseable", "hashed", "six-fields"],
)
def test_an_entry_whose_cron_breaks_the_create_rule_is_dropped(
    tmp_path: Path, cron: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A hand-edited file, or a croniter that now reads an expression differently, gets past the
    # create validation; the entry is dropped at the read rather than reaching a projection.
    good = _timer("0a1b2c3d")
    path = tmp_path / "system" / "timers.json"
    path.parent.mkdir(parents=True)
    entries = [
        good.model_dump(mode="json", by_alias=True),
        {**good.model_dump(mode="json", by_alias=True), "timerId": "1f2e3d4c", "cron": cron},
    ]
    path.write_text(json.dumps({"timers": entries}), encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.timer_store"):
        store = TimerStore(tmp_path)
    assert store.list() == (good,)
    assert len(caplog.records) == 1


def test_the_observer_is_handed_the_set_now_and_every_committed_set_after(tmp_path: Path) -> None:
    # The seam the fleet stream is fed through: every write reaches the observer, a write that
    # changes nothing does not, and the first call is the set as it already stands.
    TimerStore(tmp_path).add(_timer("0a1b2c3d"))
    store = TimerStore(tmp_path)
    seen: list[list[str]] = []
    store.observe(lambda timers: seen.append([t.timer_id for t in timers]))
    assert seen == [["0a1b2c3d"]]

    store.add(_timer("1f2e3d4c"))
    assert store.delete("ffffffff", _anything) is False
    assert store.delete("0a1b2c3d", _anything) is True
    assert seen == [["0a1b2c3d"], ["0a1b2c3d", "1f2e3d4c"], ["1f2e3d4c"]]


def test_update_replaces_one_timer_and_commits_only_a_change(tmp_path: Path) -> None:
    # The scheduler's write: a run record lands on the timer in place, a no-op writes nothing, and a
    # timer deleted meanwhile is not re-created by the write that would have updated it.
    store = TimerStore(tmp_path)
    store.add(_timer("0a1b2c3d"))
    store.add(_timer("1f2e3d4c"))
    seen: list[tuple[StoredTimer, ...]] = []
    store.observe(seen.append)
    seen.clear()

    changed = store.update("0a1b2c3d", lambda t: t.model_copy(update={"last_scheduled_for": T0}))

    assert changed is not None
    before, after = changed
    assert (before.last_scheduled_for, after.last_scheduled_for) == (None, T0)
    assert [t.timer_id for t in store.list()] == ["0a1b2c3d", "1f2e3d4c"]
    assert TimerStore(tmp_path).get("0a1b2c3d") == after
    assert len(seen) == 1

    assert store.update("0a1b2c3d", lambda t: t) == (after, after)
    assert len(seen) == 1

    store.delete("0a1b2c3d", _anything)
    assert store.update("0a1b2c3d", lambda t: t.model_copy(update={"title": "Back"})) is None
    assert [t.timer_id for t in TimerStore(tmp_path).list()] == ["1f2e3d4c"]


# --- the run logs (slice 237) ----------------------------------------------------------------

SUCCESS = TimerLogRecord.success
FAILURE = TimerLogRecord.failure


def _success(minute: int) -> TimerSuccess:
    at = T0.replace(minute=minute)
    return TimerSuccess(
        scheduled_for=at,
        started_at=at,
        ended_at=at.replace(second=30),
        env_id="kubecoderapp-kubecoder-a3efb1",
        session_name="claude-1",
        result="Done.",
    )


def _failure(minute: int) -> TimerFailure:
    at = T0.replace(minute=minute)
    return TimerFailure(
        scheduled_for=at,
        started_at=at,
        ended_at=at.replace(second=30),
        outcome=TimerFailureOutcome.failed,
        reason=TimerFailureReason.turn_error,
    )


def _lands(record: TimerSuccess | TimerFailure) -> Callable[[StoredTimer], StoredTimer]:
    field = "last_success" if isinstance(record, TimerSuccess) else "last_failure"
    return lambda timer: timer.model_copy(update={field: record, "running": None})


def test_a_run_log_is_kept_beside_the_timers_file_whole_and_survives_a_new_store(
    tmp_path: Path,
) -> None:
    # V06 / V09: beside `timers.json`, never inside it, stored as the worker answered it.
    store = TimerStore(tmp_path)
    store.add(_timer())
    lines = [f"line {n} " + "x" * 1000 for n in range(2000)]

    assert store.record_run("0a1b2c3d", SUCCESS, _lands(_success(1)), lines) is True

    assert "lines" not in store.path.read_text(encoding="utf-8")
    assert sorted(p.name for p in (tmp_path / "system" / "timer-logs").iterdir()) == [
        "0a1b2c3d-success.json"
    ]
    reopened = TimerStore(tmp_path)
    assert reopened.get("0a1b2c3d") == store.get("0a1b2c3d")
    assert reopened.run_log("0a1b2c3d", SUCCESS) == RunLog(SUCCESS, _success(1), lines)
    assert reopened.run_log("0a1b2c3d", None) == RunLog(SUCCESS, _success(1), lines)


def test_each_log_is_replaced_by_its_own_kind_and_a_record_with_none_reads_none(
    tmp_path: Path,
) -> None:
    # V08: a failure's log survives the next success; a record whose run left no log never reads
    # the previous run's.
    store = TimerStore(tmp_path)
    store.add(_timer())
    store.record_run("0a1b2c3d", FAILURE, _lands(_failure(1)), ["failed run"])
    store.record_run("0a1b2c3d", SUCCESS, _lands(_success(2)), ["first success"])
    store.record_run("0a1b2c3d", SUCCESS, _lands(_success(3)), ["second success"])

    assert store.run_log("0a1b2c3d", FAILURE) == RunLog(FAILURE, _failure(1), ["failed run"])
    assert store.run_log("0a1b2c3d", None) == RunLog(SUCCESS, _success(3), ["second success"])

    store.record_run("0a1b2c3d", FAILURE, _lands(_failure(4)), None)

    assert store.run_log("0a1b2c3d", FAILURE) == RunLog(FAILURE, _failure(4), None)
    assert store.run_log("0a1b2c3d", None) == RunLog(FAILURE, _failure(4), None)
    assert store.run_log("0a1b2c3d", SUCCESS) == RunLog(SUCCESS, _success(3), ["second success"])
    assert not (tmp_path / "system" / "timer-logs" / "0a1b2c3d-failure.json").exists()


def test_a_log_that_names_another_run_reads_as_none(tmp_path: Path) -> None:
    # V08: the log and the record are two files, not replaced as one — a log left from another run
    # (the share stopped between the two writes) is not the record's.
    store = TimerStore(tmp_path)
    store.add(_timer())
    store.record_run("0a1b2c3d", SUCCESS, _lands(_success(1)), ["the first run"])
    stale = (tmp_path / "system" / "timer-logs" / "0a1b2c3d-success.json").read_bytes()
    store.record_run("0a1b2c3d", SUCCESS, _lands(_success(2)), ["the second run"])
    (tmp_path / "system" / "timer-logs" / "0a1b2c3d-success.json").write_bytes(stale)

    assert TimerStore(tmp_path).run_log("0a1b2c3d", SUCCESS) == RunLog(SUCCESS, _success(2), None)


def test_a_timer_with_no_such_record_or_no_such_timer_reads_no_log(tmp_path: Path) -> None:
    store = TimerStore(tmp_path)
    store.add(_timer())

    assert store.run_log("0a1b2c3d", None) is None
    assert store.run_log("0a1b2c3d", SUCCESS) is None
    store.record_run("0a1b2c3d", FAILURE, _lands(_failure(1)), ["failed run"])
    assert store.run_log("0a1b2c3d", SUCCESS) is None
    assert store.run_log("ffffffff", None) is None


def test_a_run_landing_on_a_deleted_timer_writes_no_log(tmp_path: Path) -> None:
    # V09: a timer deleted mid-run leaves no log behind, as its outcome is discarded.
    store = TimerStore(tmp_path)
    store.add(_timer())
    store.delete("0a1b2c3d", _anything)

    assert store.record_run("0a1b2c3d", SUCCESS, _lands(_success(1)), ["orphan"]) is False

    assert not (tmp_path / "system" / "timer-logs").exists()
    assert store.list() == ()


def test_deleting_a_timer_deletes_both_its_logs_and_no_other(tmp_path: Path) -> None:
    # V09: every deletion goes through `delete`, which takes the timer's two logs with it.
    store = TimerStore(tmp_path)
    store.add(_timer("0a1b2c3d"))
    store.add(_timer("1f2e3d4c"))
    for timer_id in ("0a1b2c3d", "1f2e3d4c"):
        store.record_run(timer_id, SUCCESS, _lands(_success(1)), ["ok"])
        store.record_run(timer_id, FAILURE, _lands(_failure(2)), ["failed"])

    assert store.delete("0a1b2c3d", lambda _t: False) is False
    assert store.delete("0a1b2c3d", _anything) is True

    assert sorted(p.name for p in (tmp_path / "system" / "timer-logs").iterdir()) == [
        "1f2e3d4c-failure.json",
        "1f2e3d4c-success.json",
    ]
    assert store.run_log("1f2e3d4c", SUCCESS) == RunLog(SUCCESS, _success(1), ["ok"])


def test_an_unreadable_file_refuses_a_run_record(tmp_path: Path) -> None:
    (tmp_path / "system").mkdir()
    (tmp_path / "system" / "timers.json").write_text("{not json", encoding="utf-8")
    store = TimerStore(tmp_path)

    with pytest.raises(TimerStoreUnreadable):
        store.record_run("0a1b2c3d", SUCCESS, _lands(_success(1)), ["x"])
    assert not (tmp_path / "system" / "timer-logs").exists()
