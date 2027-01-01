"""The in-flight records of standalone prompt runs on the share (slice 237): one file per run, what
a restart's boot pass reads back."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.standalone_run_store import StandaloneRunStore, StoredRun

ASKED = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)


def test_a_run_in_flight_is_one_file_rewritten_whole_and_removed(
    metadata_store: MetadataStore,
) -> None:
    store = StandaloneRunStore(metadata_store.root)
    run = StoredRun(run_id="0f1e2d3c4b5a6978", repo="KubeCoderApp/KubeCoder", asked_at=ASKED)

    store.write(run)
    path = metadata_store.root / "system" / "prompt-runs" / "0f1e2d3c4b5a6978.json"
    assert json.loads(path.read_text()) == {
        "runId": "0f1e2d3c4b5a6978",
        "repo": "KubeCoderApp/KubeCoder",
        "askedAt": "2026-09-18T08:00:00Z",
        "envId": None,
        "sessionName": None,
        "startedEnvironment": False,
    }

    reached = run.model_copy(
        update={"env_id": "e-1", "session_name": "claude-1", "started_environment": True}
    )
    store.write(reached)
    assert StandaloneRunStore(metadata_store.root).in_flight() == [reached]
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no tmp file left behind

    store.remove(run.run_id)
    store.remove(run.run_id)  # a record already gone is no error
    assert store.in_flight() == []


def test_the_share_reads_back_every_run_in_the_order_it_was_asked_for(
    metadata_store: MetadataStore,
) -> None:
    store = StandaloneRunStore(metadata_store.root)
    assert store.in_flight() == []  # no directory yet: no run in flight
    later = StoredRun(run_id="aa", repo="o/A", asked_at=ASKED + timedelta(minutes=1))
    earlier = StoredRun(run_id="bb", repo="o/B", asked_at=ASKED)
    store.write(later)
    store.write(earlier)

    assert StandaloneRunStore(metadata_store.root).in_flight() == [earlier, later]


def test_a_file_that_does_not_read_is_logged_and_left(
    metadata_store: MetadataStore, caplog: pytest.LogCaptureFixture
) -> None:
    store = StandaloneRunStore(metadata_store.root)
    run = StoredRun(run_id="aa", repo="o/A", asked_at=ASKED)
    store.write(run)
    broken = store.directory / "bb.json"
    broken.write_text("{not json", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        assert store.in_flight() == [run]

    assert broken.is_file()
    assert any(str(broken) in r.getMessage() for r in caplog.records)
