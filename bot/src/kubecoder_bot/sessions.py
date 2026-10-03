"""The Claude Code session set the bot holds per environment, and the two screens it renders it on
— the Sessions list (interactive) and the Headless screen behind it.

The controller pushes the set on the fleet stream's ``sessions`` frame — env-keyed, whole-set, and
seeded on connect — so the bot never lists an environment's sessions itself: the Sessions screen
renders what this holds, and a frame re-renders it in place under the operator
(:mod:`kubecoder_bot.events`). It is all in memory and disposable like the rest of what the bot
holds; a reconnect re-seeds it from the stream.

Rendering the list and stashing what it rendered are one act, which is why they are one function:
a row addresses its session by index into the exact list on screen (D146), so a re-render that did
not re-stash would let a tap resolve a row the operator never saw. The stash slot is the message's,
not the env's alone — a chat can hold two of an env's screens at once, and re-rendering one must not
re-address the other.
"""

from __future__ import annotations

from kubecoder_contracts import SessionMode, SessionView

from . import render
from .stash import HEADLESS_STASH, SESSION_STASH, screen_token, stash_put


class SessionSets:
    """The session set the stream last pushed per env, shared by the handler layer (which renders
    the Sessions screen from it) and the renderer (which folds each frame into it)."""

    def __init__(self) -> None:
        self._sets: dict[str, list[SessionView]] = {}

    def observe(self, env_id: str, sessions: list[SessionView]) -> None:
        """Adopt one pushed set, REPLACING what was held for that env — the frame carries the whole
        set, never a delta."""
        self._sets[env_id] = list(sessions)

    def sessions(self, env_id: str) -> list[SessionView]:
        """The env's set as the bot holds it — empty for an env no frame has reached yet, which
        :meth:`holds` tells apart from a pushed empty set."""
        return list(self._sets.get(env_id, ()))

    def holds(self, env_id: str) -> bool:
        """Whether a frame has brought the env's set. The controller publishes an empty set
        explicitly, so before one arrives the bot does not know the env has none."""
        return env_id in self._sets

    def forget(self, env_id: str) -> None:
        """Drop a departed env's set."""
        self._sets.pop(env_id, None)


def _of_mode(sessions: list[SessionView], mode: SessionMode) -> list[SessionView]:
    """One kind's half of a pushed set, in the order the worker listed it."""
    return [session for session in sessions if session.mode is mode]


def render_sessions(
    chat_data: dict, message_id: int, env_id: str, sessions: list[SessionView]
) -> render.RenderedMessage:
    """Render the env's Sessions list into ``message_id`` and stash the exact list it rendered under
    that message's slot — where a row's ``<envtok>:<ref>`` is MINTED (D146). Every other screen
    addressed by that ref (the detail, the stop confirm) inherits it from the stash rather than
    re-listing, and it is the message that scopes the slot they share
    (:func:`kubecoder_bot.stash.screen_token`).

    The list is the set's **interactive** half (#724): the headless sessions are one screen across,
    and what stays here is their count, which is what the ``Headless (n)`` control is gated on."""
    shown = _of_mode(sessions, SessionMode.interactive)
    stash_put(
        chat_data,
        SESSION_STASH,
        screen_token(message_id, render.envtok(env_id)),
        (env_id, shown),
    )
    return render.sessions_view(
        env_id, shown, headless_count=len(_of_mode(sessions, SessionMode.headless))
    )


def render_headless(
    chat_data: dict, message_id: int, env_id: str, sessions: list[SessionView]
) -> render.RenderedMessage:
    """Render the env's Headless screen into ``message_id``, the same render-and-stash act one
    screen across — the set's headless half, under the SAME message slot but in its own stash, so
    the two screens' indices never resolve into each other's list."""
    shown = _of_mode(sessions, SessionMode.headless)
    stash_put(
        chat_data,
        HEADLESS_STASH,
        screen_token(message_id, render.envtok(env_id)),
        (env_id, shown),
    )
    return render.headless_sessions_view(env_id, shown)
