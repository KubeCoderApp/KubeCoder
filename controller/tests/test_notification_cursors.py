"""The per-client notification cursor on the share (slice 182) — :class:`NotificationCursorStore`.

What the fleet stream does with a position it reads back is in ``test_fleet_stream.py``; what the
share holds, and what an unusable file degrades to, is here.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from kubecoder_controller.notification_cursors import NotificationCursorStore


def test_a_client_the_share_holds_nothing_for_has_no_cursor(tmp_path: Path) -> None:
    # The first-ever connect, and the first-ever start of a fresh controller: no file at all.
    store = NotificationCursorStore(tmp_path)
    assert store.read("bot") is None


def test_a_recorded_position_survives_a_new_store_over_the_same_share(tmp_path: Path) -> None:
    # The cursor is durable, which is the whole reason it is not held in memory: the controller
    # process it was recorded by is gone by the time it is read back.
    NotificationCursorStore(tmp_path).record("bot", 42)
    assert NotificationCursorStore(tmp_path).read("bot") == 42
    # Beside the repo MRU, under `system/` — the share's durable-small-state idiom (D046/D061).
    expected = tmp_path / "system" / "notification-cursors.json"
    assert NotificationCursorStore(tmp_path).path == expected


def test_one_clients_position_does_not_clobber_anothers(tmp_path: Path) -> None:
    # One file, every client: `record` is a read-modify-write over the whole map, so the bot
    # advancing must not reset the adapter.
    store = NotificationCursorStore(tmp_path)
    store.record("bot", 7)
    store.record("mcp", 3)
    store.record("bot", 9)
    assert (store.read("bot"), store.read("mcp")) == (9, 3)


def test_a_write_leaves_no_partial_file_behind(tmp_path: Path) -> None:
    # tmp + rename, like every other write on the share: the temp file is renamed, never left.
    store = NotificationCursorStore(tmp_path)
    store.record("bot", 1)
    assert [p.name for p in (tmp_path / "system").iterdir()] == ["notification-cursors.json"]


def test_an_unusable_file_reads_as_no_cursor(tmp_path: Path) -> None:
    # A connect is never refused over the cursor, so every shape that is not a position degrades to
    # "no position" — which lands the client at the head of the log rather than in an error.
    store = NotificationCursorStore(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    for content in ('not json at all', '[]', '{"cursors": []}', '{"cursors": {"bot": "seven"}}'):
        store.path.write_text(content, encoding="utf-8")
        assert store.read("bot") is None

    # ...and a store that degraded still records: the next write replaces the unusable file. That
    # write-back is deliberate here and NOT the credential store's refusal (slice 190): a lost
    # position costs a replay from the head of the log, which the channel is built to absorb.
    store.record("bot", 5)
    assert store.read("bot") == 5


def test_a_present_unreadable_file_is_logged_and_an_absent_one_is_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # V05: the degrade says so, naming the file and what it costs — every client replaying from the
    # head, and the next recorded cursor writing over whatever the file held. An ABSENT file is a
    # share nobody has been delivered from yet and stays silent.
    caplog.set_level(logging.ERROR)
    store = NotificationCursorStore(tmp_path)
    assert store.read("bot") is None
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    store.path.parent.mkdir(parents=True, exist_ok=True)
    for content in ("not json at all", '{"cursors": []}'):
        caplog.clear()
        store.path.write_text(content, encoding="utf-8")
        assert store.read("bot") is None
        logged = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert "notification-cursors.json" in logged
        assert "replays the notification log from its head" in logged
