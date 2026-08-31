"""The Claude Code session set the bot holds per environment, and the Sessions list it renders.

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

from kubecoder_contracts import SessionView

from . import render
from .stash import SESSION_STASH, screen_token, stash_put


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
        """The env's set as the bot holds it. The controller publishes an empty set explicitly, so
        the empty answer here covers only an env seen before its first session frame."""
        return list(self._sets.get(env_id, ()))

    def forget(self, env_id: str) -> None:
        """Drop a departed env's set."""
        self._sets.pop(env_id, None)


def render_sessions(
    chat_data: dict, message_id: int, env_id: str, sessions: list[SessionView]
) -> render.RenderedMessage:
    """Render the env's Sessions list into ``message_id`` and stash the exact list it rendered under
    that message's slot — where a row's ``<envtok>:<index>`` is MINTED (D146). Every other screen
    addressed by that index (the detail, the stop confirm) inherits it from the stash rather than
    re-listing, and it is the message that scopes the slot they share
    (:func:`kubecoder_bot.stash.screen_token`)."""
    stash_put(
        chat_data,
        SESSION_STASH,
        screen_token(message_id, render.envtok(env_id)),
        (env_id, sessions),
    )
    return render.sessions_view(env_id, sessions)
