"""The per-chat stashes keyed by the message showing a screen (D146), and moving them when a view
rendered for one message is written to another (spec §3.1 re-send, §3.4 edit fallback)."""

from __future__ import annotations

from kubecoder_bot import stash


def test_moving_a_message_re_addresses_every_slot_scoped_to_it_and_only_those() -> None:
    chat_data: dict = {}
    for key in (stash.SESSION_STASH, stash.HEADLESS_STASH, stash.CWD_CANDIDATES):
        stash.stash_put(chat_data, key, stash.screen_token(80, "tok"), ("e-1", [key]))
        stash.stash_put(chat_data, key, stash.screen_token(800, "tok"), ("e-2", [key]))
    stash.stash_put(chat_data, stash.TIMER_STASH, "80", ("gen", ["t-1"]))
    stash.stash_put(chat_data, stash.TIMER_STASH, "800", ("gen2", ["t-2"]))

    stash.move_message(chat_data, 80, 81)

    for key in (stash.SESSION_STASH, stash.HEADLESS_STASH, stash.CWD_CANDIDATES):
        assert stash.stash_get(chat_data, key, stash.screen_token(81, "tok")) == ("e-1", [key])
        assert stash.stash_get(chat_data, key, stash.screen_token(80, "tok")) is None
        assert stash.stash_get(chat_data, key, stash.screen_token(800, "tok")) == ("e-2", [key])
    assert stash.stash_get(chat_data, stash.TIMER_STASH, "81") == ("gen", ["t-1"])
    assert stash.stash_get(chat_data, stash.TIMER_STASH, "80") is None
    assert stash.stash_get(chat_data, stash.TIMER_STASH, "800") == ("gen2", ["t-2"])


def test_moving_a_message_with_no_slots_is_nothing() -> None:
    chat_data: dict = {}
    stash.move_message(chat_data, 80, 81)
    assert chat_data == {}
