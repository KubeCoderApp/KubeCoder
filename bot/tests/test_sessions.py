"""``SessionSets`` — the Claude Code session set the bot holds per environment.

Whole-set, pushed, and the only thing the Sessions screen renders from: the bot makes no session
call of its own, so what this holds is what the operator sees.
"""

from __future__ import annotations

from kubecoder_bot.sessions import SessionSets

from .conftest import make_session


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
