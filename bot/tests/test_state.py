from __future__ import annotations

from kubecoder_bot.render import EnvList
from kubecoder_bot.state import BotState, SessionScreen, TimerClaim, TimerScreen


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
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    state.track_list_message(chat_id=20, message_id=200, view=EnvList.stopped)
    # a newer list message in chat 10, showing the other list
    state.track_list_message(chat_id=10, message_id=101, view=EnvList.stopped)
    assert sorted(state.list_messages()) == [(10, 101, EnvList.stopped), (20, 200, EnvList.stopped)]


def test_a_card_keeps_its_origin_while_its_message_is_the_card() -> None:  # 229 V15
    state = BotState()
    state.track_message("env-1", chat_id=10, message_id=100, origin=EnvList.stopped)
    state.track_message("env-1", chat_id=10, message_id=100)  # a screen of the card backing out
    assert state.card_origin("env-1", 10, 100) is EnvList.stopped
    state.track_message("env-1", chat_id=10, message_id=101)  # the card moved to a new message
    assert state.card_origin("env-1", 10, 101) is EnvList.active
    assert state.card_origin("env-1", 10, 100) is EnvList.active

    state.track_message("env-1", chat_id=10, message_id=101, origin=EnvList.stopped)
    state.track_list_message(chat_id=10, message_id=101, view=EnvList.active)  # now the list
    state.track_message("env-1", chat_id=10, message_id=101)
    assert state.card_origin("env-1", 10, 101) is EnvList.active


def test_one_message_renders_one_view() -> None:
    # A message that becomes the list stops being the env card it was, and vice versa — otherwise
    # a later frame rewrites one view into the other.
    state = BotState()
    state.track_message("env-1", chat_id=10, message_id=100)
    state.track_message("env-1", chat_id=20, message_id=100)  # same id, another chat
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    assert state.messages_for("env-1") == [(20, 100)]  # only chat 10's claim released
    assert state.list_messages() == [(10, 100, EnvList.active)]

    state.track_message("env-1", chat_id=10, message_id=100)
    assert sorted(state.messages_for("env-1")) == [(10, 100), (20, 100)]
    assert state.list_messages() == []


def test_untracking_a_list_message_is_keyed_on_the_message() -> None:
    state = BotState()
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    state.untrack_list_message(chat_id=10, message_id=99)  # an older message, not this list
    assert state.list_messages() == [(10, 100, EnvList.active)]
    state.untrack_list_message(chat_id=10, message_id=100)
    assert state.list_messages() == []


def test_a_session_screen_claim_is_keyed_on_the_message() -> None:
    # Two envs' session screens can be open in one chat at once (each is edited into that env's own
    # tracked message), so the claim is keyed by (chat, message) and carries the env it belongs to.
    state = BotState()
    state.track_session_screen("env-1", chat_id=10, message_id=100, screen=SessionScreen.listing)
    state.track_session_screen("env-2", chat_id=10, message_id=101, screen=SessionScreen.frozen)
    assert state.holds_session_screen(10, 100)
    assert state.holds_session_screen(10, 101)
    assert not state.holds_session_screen(10, 999)
    assert state.session_screens("env-1") == [(10, 100, SessionScreen.listing)]
    assert state.session_screens("env-2") == [(10, 101, SessionScreen.frozen)]


def test_a_session_screen_claim_is_released_by_the_view_that_replaces_it() -> None:
    # One message renders one view: claiming a message for the env card or for the env list drops
    # whatever session screen it was showing, so the next state frame edits it again.
    state = BotState()
    state.track_session_screen("env-1", chat_id=10, message_id=100, screen=SessionScreen.listing)
    state.track_message("env-1", chat_id=10, message_id=100)
    assert not state.holds_session_screen(10, 100)

    state.track_session_screen("env-1", chat_id=10, message_id=100, screen=SessionScreen.listing)
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    assert not state.holds_session_screen(10, 100)

    # and the recovery terminal releases it directly, by message
    state.track_session_screen("env-1", chat_id=10, message_id=100, screen=SessionScreen.frozen)
    state.untrack_session_screen(10, 100)
    assert state.session_screens("env-1") == []


def test_untracking_a_departed_env_drops_its_session_screens() -> None:
    state = BotState()
    state.track_session_screen("env-1", chat_id=10, message_id=100, screen=SessionScreen.listing)
    state.track_session_screen("env-2", chat_id=10, message_id=101, screen=SessionScreen.listing)
    state.untrack_env("env-1")
    assert state.session_screens("env-1") == []
    assert state.session_screens("env-2") == [(10, 101, SessionScreen.listing)]


# --- 228: the Timers screens --------------------------------------------------------------------

_LISTING = TimerClaim(TimerScreen.listing)
_DETAIL = TimerClaim(TimerScreen.detail, "3f9a1c2e", "ab12cd34", "0")


def test_a_timer_screen_claim_is_keyed_on_the_message() -> None:
    state = BotState()
    state.track_timer_screen(chat_id=10, message_id=100, claim=_LISTING)
    state.track_timer_screen(chat_id=10, message_id=101, claim=_DETAIL)
    assert state.timer_screens() == [(10, 100, _LISTING), (10, 101, _DETAIL)]
    state.track_timer_screen(chat_id=10, message_id=101, claim=_LISTING)  # latest wins
    assert state.timer_screens() == [(10, 100, _LISTING), (10, 101, _LISTING)]


def test_a_timer_screen_is_one_view_among_the_others() -> None:
    # Claiming a message for a Timers screen releases the env list, env card and session screen
    # claims on it — else the next state frame rewrites the Timers screen into its old view — and
    # claiming it for any of those releases the Timers screen.
    state = BotState()
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    state.track_message("env-1", chat_id=10, message_id=101)
    state.track_session_screen("env-1", chat_id=10, message_id=101, screen=SessionScreen.listing)
    state.track_timer_screen(chat_id=10, message_id=100, claim=_LISTING)
    state.track_timer_screen(chat_id=10, message_id=101, claim=_LISTING)
    assert state.list_messages() == []
    assert state.messages_for("env-1") == []
    assert not state.holds_session_screen(10, 101)

    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    state.track_message("env-1", chat_id=10, message_id=101)
    assert state.timer_screens() == []


def test_releasing_a_message_drops_every_claim_on_it() -> None:
    # The Home hub is a view no frame re-renders: the message it lands on holds nothing.
    state = BotState()
    state.track_list_message(chat_id=10, message_id=100, view=EnvList.active)
    state.release_message(10, 100)
    assert state.list_messages() == []
    state.track_timer_screen(chat_id=10, message_id=100, claim=_DETAIL)
    state.track_timer_screen(chat_id=10, message_id=101, claim=_LISTING)
    state.release_message(10, 100)
    assert state.timer_screens() == [(10, 101, _LISTING)]
