"""``SessionSets`` — the Claude Code session set the bot holds per environment — and the two
render-and-stash functions that split it across the Sessions list and the Headless screen.

Whole-set, pushed, and the only thing either screen renders from: the bot makes no session call of
its own, so what this holds is what the operator sees.
"""

from __future__ import annotations

from kubecoder_bot import stash
from kubecoder_bot.render import envtok
from kubecoder_bot.sessions import SessionSets, render_headless, render_sessions
from kubecoder_contracts import SessionMode, SessionView

from .conftest import make_session


def _headless(name: str = "agent") -> SessionView:
    return make_session(name, mode=SessionMode.headless)


def test_a_pushed_set_replaces_what_was_held() -> None:
    # The frame carries the whole set, never a delta, so folding one in REPLACES the env's list —
    # a session that ended is gone from what the bot holds because it is absent, not because
    # anything said so.
    sets = SessionSets()
    sets.observe("e-1", [make_session("claude"), make_session("claude-2")])
    assert [s.name for s in sets.sessions("e-1")] == ["claude", "claude-2"]

    sets.observe("e-1", [make_session("claude-2")])
    assert [s.name for s in sets.sessions("e-1")] == ["claude-2"]


def test_an_env_nothing_was_pushed_for_reads_as_empty() -> None:
    sets = SessionSets()
    assert sets.sessions("e-1") == []


def test_the_sets_are_per_env_and_a_departed_env_is_forgotten() -> None:
    sets = SessionSets()
    sets.observe("e-1", [make_session("claude")])
    sets.observe("e-2", [make_session("claude-9")])
    assert [s.name for s in sets.sessions("e-2")] == ["claude-9"]

    sets.forget("e-1")
    assert sets.sessions("e-1") == []
    assert [s.name for s in sets.sessions("e-2")] == ["claude-9"]


def test_the_list_renders_and_stashes_the_interactive_half_only() -> None:  # V09
    # The Sessions list shows interactive sessions only, and what it stashes is exactly what it
    # rendered — so a row's index runs into the list on screen, never into the whole set (D146).
    chat_data: dict = {}
    pushed = [make_session("claude"), _headless("agent"), make_session("claude-2")]

    rendered = render_sessions(chat_data, 80, "e-1", pushed)

    slot = stash.screen_token(80, envtok("e-1"))
    env_id, stashed = chat_data[stash.SESSION_STASH][slot]
    assert env_id == "e-1"
    assert [s.name for s in stashed] == ["claude", "claude-2"]
    assert rendered.text == "<b>Sessions</b> (2)"
    assert "Headless (1)" in [b.text for row in rendered.buttons for b in row]


def test_the_headless_screen_stashes_its_own_half_under_the_same_slot() -> None:  # V10 / D146
    # Both screens render into one message and so mint the SAME slot: they are kept apart by
    # holding separate stashes, which is what lets an "h" ref resolve the headless list while a
    # bare index at the same position resolves the interactive one.
    chat_data: dict = {}
    pushed = [make_session("claude"), _headless("agent"), _headless("agent-2")]

    render_sessions(chat_data, 80, "e-1", pushed)
    rendered = render_headless(chat_data, 80, "e-1", pushed)

    slot = stash.screen_token(80, envtok("e-1"))
    assert [s.name for s in chat_data[stash.SESSION_STASH][slot][1]] == ["claude"]
    assert [s.name for s in chat_data[stash.HEADLESS_STASH][slot][1]] == ["agent", "agent-2"]
    assert rendered.text == "<b>Headless</b> (2)"


def test_both_halves_keep_the_order_the_worker_listed() -> None:
    # Neither screen re-sorts: the set arrives in the worker's order and each half keeps it.
    chat_data: dict = {}
    pushed = [_headless("z-agent"), make_session("z"), make_session("a"), _headless("a-agent")]

    render_sessions(chat_data, 80, "e-1", pushed)
    render_headless(chat_data, 80, "e-1", pushed)

    slot = stash.screen_token(80, envtok("e-1"))
    assert [s.name for s in chat_data[stash.SESSION_STASH][slot][1]] == ["z", "a"]
    assert [s.name for s in chat_data[stash.HEADLESS_STASH][slot][1]] == ["z-agent", "a-agent"]
