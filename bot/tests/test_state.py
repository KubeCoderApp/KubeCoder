from __future__ import annotations

from kubecoder_bot.state import BotState


def test_env_message_tracking_latest_wins_per_chat() -> None:
    state = BotState()
    state.track_message("env-1", chat_id=10, message_id=100)
    state.track_message("env-1", chat_id=20, message_id=200)
    state.track_message("env-1", chat_id=10, message_id=101)  # newer message in chat 10
    assert sorted(state.messages_for("env-1")) == [(10, 101), (20, 200)]

    state.untrack_env("env-1")
    assert state.messages_for("env-1") == []


def test_list_message_tracking_latest_wins_per_chat() -> None:
    state = BotState()
    state.track_list_message(chat_id=10, message_id=100)
    state.track_list_message(chat_id=20, message_id=200)
    state.track_list_message(chat_id=10, message_id=101)  # a newer list message in chat 10
    assert sorted(state.list_messages()) == [(10, 101), (20, 200)]


def test_one_message_renders_one_view() -> None:
    # A message that becomes the list stops being the env card it was, and vice versa — otherwise
    # a later event rewrites one view into the other.
    state = BotState()
    state.track_message("env-1", chat_id=10, message_id=100)
    state.track_message("env-1", chat_id=20, message_id=100)  # same id, another chat
    state.track_list_message(chat_id=10, message_id=100)
    assert state.messages_for("env-1") == [(20, 100)]  # only chat 10's claim released
    assert state.list_messages() == [(10, 100)]

    state.track_message("env-1", chat_id=10, message_id=100)
    assert sorted(state.messages_for("env-1")) == [(10, 100), (20, 100)]
    assert state.list_messages() == []


def test_untracking_a_list_message_is_keyed_on_the_message() -> None:
    state = BotState()
    state.track_list_message(chat_id=10, message_id=100)
    state.untrack_list_message(chat_id=10, message_id=99)  # an older message, not this list
    assert state.list_messages() == [(10, 100)]
    state.untrack_list_message(chat_id=10, message_id=100)
    assert state.list_messages() == []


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
