from __future__ import annotations

from kubecoder_bot.state import BotState

from .conftest import repo_item


def test_create_workflow_lifecycle() -> None:
    state = BotState()
    assert state.is_awaiting_repo(1) is False

    state.begin_create(1, [repo_item("a/b"), repo_item("c/d")])
    assert state.is_awaiting_repo(1) is True
    assert state.candidate(1, 1).repo == "c/d"
    assert state.candidate(1, 5) is None  # out of range

    state.reset_workflow(1)
    assert state.is_awaiting_repo(1) is False
    assert state.candidate(1, 0) is None


def test_candidates_replaced_by_search() -> None:
    state = BotState()
    state.begin_create(1, [repo_item("a/b")])
    state.set_candidates(1, [repo_item("x/y"), repo_item("z/w")])
    assert state.candidate(1, 0).repo == "x/y"


def test_chats_are_independent() -> None:
    state = BotState()
    state.begin_create(1, [repo_item("a/b")])
    assert state.is_awaiting_repo(2) is False


def test_env_message_tracking_latest_wins_per_chat() -> None:
    state = BotState()
    state.track_message("env-1", chat_id=10, message_id=100)
    state.track_message("env-1", chat_id=20, message_id=200)
    state.track_message("env-1", chat_id=10, message_id=101)  # newer message in chat 10
    assert sorted(state.messages_for("env-1")) == [(10, 101), (20, 200)]

    state.untrack_env("env-1")
    assert state.messages_for("env-1") == []


def test_event_dedup() -> None:
    state = BotState(seen_max=3)
    assert state.mark_seen("a") is True
    assert state.mark_seen("a") is False  # duplicate
    assert state.mark_seen("b") is True


def test_event_dedup_evicts_oldest_beyond_cap() -> None:
    state = BotState(seen_max=2)
    state.mark_seen("a")
    state.mark_seen("b")
    state.mark_seen("c")  # evicts "a"
    assert state.mark_seen("a") is True  # "a" forgotten → treated as new again
    assert state.mark_seen("c") is False  # "c" still remembered
