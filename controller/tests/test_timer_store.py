"""The durable timer store on the share (slice 227) — :class:`TimerStore`.

What the routes make of it is ``test_timers.py``; what the share holds, what survives a new process
and what an unusable file degrades to is here.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kubecoder_contracts import (
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerJudgedEnvironment,
    TimerRunning,
)
from kubecoder_controller.timer_store import StoredTimer, TimerStore, TimerStoreUnreadable

T0 = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)


def _timer(timer_id: str = "0a1b2c3d", **fields: object) -> StoredTimer:
    values: dict[str, object] = {
        "timer_id": timer_id,
        "repo": "pvginkel/KubeCoder",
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
        env_id="pvginkel-kubecoder-a3efb1",
        started_environment=True,
    )
    failure = TimerFailure(
        scheduled_for=T0,
        started_at=T0,
        ended_at=T0,
        outcome=TimerFailureOutcome.skipped,
        reason=TimerFailureReason.in_use,
        judged=[TimerJudgedEnvironment(env_id="pvginkel-kubecoder-a3efb1", detail="busy")],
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
        "repo": "pvginkel/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the board.",
        "cron": "0 3 * * *",
        "createdAt": "2026-09-18T08:00:00Z",
        "lastSuccess": {
            **record,
            "envId": "pvginkel-kubecoder-a3efb1",
            "sessionName": "claude",
            "result": "Done.",
        },
        "lastFailure": {
            **record,
            "outcome": "failed",
            "reason": "timeout",
            "envId": "pvginkel-kubecoder-a3efb1",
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


def test_the_file_is_camel_case_under_a_timers_list_and_written_whole(tmp_path: Path) -> None:
    store = TimerStore(tmp_path)
    store.add(_timer())
    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert [entry["timerId"] for entry in data["timers"]] == ["0a1b2c3d"]
    assert data["timers"][0]["createdAt"] == "2026-09-18T08:00:00Z"
    # Nothing a read computes or echoes is stored.
    assert "nextRunAt" not in data["timers"][0]
    assert "timezone" not in data["timers"][0]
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
        {"timerId": "1f2e3d4c", "repo": "pvginkel/KubeCoder"},  # no title, prompt, schedule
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
