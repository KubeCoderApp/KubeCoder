from __future__ import annotations

from kubecoder_bot.render import EnvList
from kubecoder_bot.state import (
    HOME,
    BotState,
    Change,
    EnvListView,
    EnvScreen,
    EnvView,
    Feed,
    Live,
)

_CARD = EnvView("env-1", EnvList.stopped, EnvScreen.card)


def test_each_chat_holds_one_live_message_and_the_latest_wins() -> None:  # 241 §3.4
    # One fact per chat: recording a view makes its message live and replaces whatever was live
    # there before — another message, or another view on the same one.
    state = BotState()
    state.show(10, 100, EnvListView(EnvList.active))
    state.show(20, 200, _CARD)
    state.show(10, 101, _CARD)  # a newer message in chat 10
    assert state.live(10) == Live(101, _CARD)
    assert state.live(20) == Live(200, _CARD)  # each chat keeps its own

    state.show(10, 101, HOME)  # the same message, now another view
    assert state.live(10) == Live(101, HOME)
    assert state.live(30) is None  # a chat the bot has not written to holds none


def test_a_screen_of_an_env_carries_the_list_its_card_came_from() -> None:  # 229 V15
    state = BotState()
    state.show(10, 100, _CARD)
    assert state.origin(10, 100, "env-1") is EnvList.stopped
    assert state.origin(10, 101, "env-1") is EnvList.active  # another message: not that card
    assert state.origin(10, 100, "env-2") is EnvList.active  # another env's screen
    assert state.origin(20, 100, "env-1") is EnvList.active  # another chat

    state.show(10, 100, EnvListView(EnvList.stopped))  # the card became a list
    assert state.origin(10, 100, "env-1") is EnvList.active


def test_a_handler_write_keeps_the_changes_it_took_over_for_a_back_out_only() -> None:  # V05, V20
    # A change marked before the handler took the lock was folded into what the bot holds before
    # the handler resolved its view: no repaint renders it again, while it still backs out a view
    # whose subject it removed.
    chat = BotState().chat(10)
    chat.pending.add(Change(Feed.env, "env-1"))
    chat.marks += 1
    chat.begin_handler()
    chat.handler_wrote()
    chat.end_handler()
    assert chat.pending == set()
    assert chat.shown == {Change(Feed.env, "env-1")}


def test_a_change_marked_while_a_handler_ran_outlives_its_write() -> None:  # 241 V20
    chat = BotState().chat(10)
    chat.begin_handler()
    chat.pending.add(Change(Feed.env, "env-1"))  # the frame lands mid-handler
    chat.marks += 1
    chat.handler_wrote()
    chat.end_handler()
    assert chat.pending == {Change(Feed.env, "env-1")}


def test_a_handler_that_writes_nothing_leaves_the_pending_changes() -> None:  # 241 V20
    chat = BotState().chat(10)
    chat.pending.add(Change(Feed.timer, "t-1"))
    chat.marks += 1
    chat.begin_handler()
    chat.end_handler()
    assert chat.pending == {Change(Feed.timer, "t-1")}
