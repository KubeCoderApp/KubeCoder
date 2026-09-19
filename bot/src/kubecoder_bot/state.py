"""The bot-global message tracking (D040). All of it lives in memory and is disposable — the bot
reconciles real env state from the controller (D024), so losing this on restart is harmless:

- **Env→message tracking** — which Telegram message renders a given env, per chat, so a
  state frame can edit that message in place instead of posting a new one, and which env list
  that card's « Back returns to.
- **List→message tracking** — which message renders an env list, per chat, and which of the two
  lists it shows, so a state frame re-renders it in place as that list. A list message has no
  single env id, so it is keyed by chat rather than living in the env map; the two are mutually
  exclusive on one message, because one message renders one view.
- **Session-screen tracking** — which messages currently show one of an env's session screens
  rather than its card. An env's session screens are edited into the env's own tracked message, so
  without this a state frame would replace the screen the operator is on with the env card; with
  it, that frame leaves the message alone and a pushed session set re-renders the Sessions list
  there instead.
- **Timers-screen tracking** — which messages show one of the Timers screens, so a pushed timer
  change re-renders them in place. A Timers screen belongs to no env, so it is keyed by the message
  like a session screen, but it is a view of its own: claiming a message for one releases every
  other claim on it.

The per-chat ``/create`` workflow state (whether a chat is awaiting a repo, and its repo
candidate list) lives in the PTB :class:`~telegram.ext.ConversationHandler` and
``context.chat_data`` — not here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from .render import EnvList


class SessionScreen(StrEnum):
    """Which of an env's session screens a message shows.

    ``listing`` is the Sessions list and ``headless`` the Headless screen behind it — the two
    screens a pushed session set re-renders, each from its own half of the set. ``frozen`` is the
    session detail, its stop confirm and the launch-folder picker: each renders from what one of
    those lists stashed, so a pushed set must leave them exactly as they are or a row tap would
    resolve against a list the operator never saw."""

    listing = "listing"
    headless = "headless"
    frozen = "frozen"


class TimerScreen(StrEnum):
    """Which of the Timers screens a message shows: the list of every project's timers, one
    timer's detail, or that detail's delete confirm."""

    listing = "listing"
    detail = "detail"
    confirm = "confirm"


@dataclass(frozen=True)
class TimerClaim:
    """A message's Timers screen. A detail or confirm names its timer and the
    ``<gentoken>:<index>`` row address its controls carry — what a re-render of it carries on
    (D146); the listing names neither."""

    screen: TimerScreen
    timer_id: str = ""
    token: str = ""
    index: str = ""


class BotState:
    def __init__(self) -> None:
        # env_id -> {chat_id: (message_id, origin)}: the message rendering this env in each chat,
        # and the env list that card's « Back returns to.
        self._env_messages: dict[str, dict[int, tuple[int, EnvList]]] = {}
        # chat_id -> (message_id, view): the message rendering an env list in that chat, and which.
        self._list_messages: dict[int, tuple[int, EnvList]] = {}
        # (chat_id, message_id) -> (env_id, screen): the messages showing one of an env's session
        # screens instead of its card, and which screen each shows.
        self._session_screens: dict[tuple[int, int], tuple[str, SessionScreen]] = {}
        # (chat_id, message_id) -> the Timers screen that message shows.
        self._timer_screens: dict[tuple[int, int], TimerClaim] = {}
        # Every writer of a list message holds this across BOTH resolving the fleet and writing
        # it — the stream's refresh and the handler's own render alike. The stream renders one env
        # at a time while the list is fleet-wide and a handler resolves its own fleet by fetching:
        # two writers that each resolved their own fleet can land in either order, and the older
        # one landing last leaves the list behind the fleet. Holding the lock across the pair
        # makes the last write the one that read the fleet last.
        self.list_lock = asyncio.Lock()

    # --- env → message tracking --------------------------------------------------------

    def track_message(
        self, env_id: str, chat_id: int, message_id: int, origin: EnvList | None = None
    ) -> None:
        """Remember that ``message_id`` in ``chat_id`` renders ``env_id`` (latest wins), its
        « Back returning to the ``origin`` list. ``None`` keeps the origin the message already
        holds as this env's card — a screen reached from the card backing out onto it, or an
        action re-rendering it — and :meth:`card_origin`'s active list for any other message. The
        message stops being the chat's env list if it was one: a card the operator tapped into
        must not be re-rendered as the list it came from."""
        if origin is None:
            origin = self.card_origin(env_id, chat_id, message_id)
        self._env_messages.setdefault(env_id, {})[chat_id] = (message_id, origin)
        self.untrack_list_message(chat_id, message_id)
        self.untrack_session_screen(chat_id, message_id)
        self.untrack_timer_screen(chat_id, message_id)

    def messages_for(self, env_id: str) -> list[tuple[int, int]]:
        return [(chat_id, held[0]) for chat_id, held in self._env_messages.get(env_id, {}).items()]

    def card_origin(self, env_id: str, chat_id: int, message_id: int) -> EnvList:
        """The env list ``env_id``'s card on ``message_id`` returns to — the active list when that
        message is not the env's tracked card in ``chat_id``."""
        held = self._env_messages.get(env_id, {}).get(chat_id)
        return held[1] if held is not None and held[0] == message_id else EnvList.active

    def untrack_env(self, env_id: str) -> None:
        self._env_messages.pop(env_id, None)
        self.untrack_session_screens(env_id)

    # --- env list → message tracking ---------------------------------------------------

    def track_list_message(self, chat_id: int, message_id: int, view: EnvList) -> None:
        """Remember that ``message_id`` in ``chat_id`` renders the ``view`` env list (latest wins
        per chat), and drop every env's claim on that same message — a message that has become the
        list must not be re-rendered as the env card it used to be."""
        self._list_messages[chat_id] = (message_id, view)
        self._untrack_env_claims(chat_id, message_id)
        self.untrack_session_screen(chat_id, message_id)
        self.untrack_timer_screen(chat_id, message_id)

    def _untrack_env_claims(self, chat_id: int, message_id: int) -> None:
        for chats in self._env_messages.values():
            held = chats.get(chat_id)
            if held is not None and held[0] == message_id:
                del chats[chat_id]

    def list_messages(self) -> list[tuple[int, int, EnvList]]:
        """Every message rendering an env list, with the list it shows."""
        return [(chat_id, *held) for chat_id, held in self._list_messages.items()]

    def untrack_list_message(self, chat_id: int, message_id: int) -> None:
        """Drop the chat's list claim when ``message_id`` is the message holding it — that message
        has been rewritten into another view. Keyed on the message, so a route acting on an older
        message never retires a newer list."""
        held = self._list_messages.get(chat_id)
        if held is not None and held[0] == message_id:
            del self._list_messages[chat_id]

    # --- session-screen tracking -------------------------------------------------------

    def track_session_screen(
        self, env_id: str, chat_id: int, message_id: int, screen: SessionScreen
    ) -> None:
        """Remember that ``message_id`` shows one of ``env_id``'s session screens. The claim is
        held until that message renders something else, which is what the env-card and list claims
        release on their way in — one message renders one view."""
        self._session_screens[(chat_id, message_id)] = (env_id, screen)

    def untrack_session_screen(self, chat_id: int, message_id: int) -> None:
        """Release the claim on a message that has been rendered into something else."""
        self._session_screens.pop((chat_id, message_id), None)

    def untrack_session_screens(self, env_id: str) -> None:
        """Release every claim held for ``env_id``: the env is gone, and so are its screens — the
        departure line belongs on them like on any of its other messages."""
        for key in [k for k, (held, _) in self._session_screens.items() if held == env_id]:
            del self._session_screens[key]

    def holds_session_screen(self, chat_id: int, message_id: int) -> bool:
        """Whether the message is showing a session screen — the test a state frame takes before
        editing an env's card into it."""
        return (chat_id, message_id) in self._session_screens

    def session_screens(self, env_id: str) -> list[tuple[int, int, SessionScreen]]:
        """Every message showing one of this env's session screens, with the screen it shows."""
        return [
            (chat_id, message_id, screen)
            for (chat_id, message_id), (held, screen) in self._session_screens.items()
            if held == env_id
        ]

    # --- Timers-screen tracking --------------------------------------------------------

    def track_timer_screen(self, chat_id: int, message_id: int, claim: TimerClaim) -> None:
        """Remember that ``message_id`` shows the Timers screen ``claim`` names, releasing every
        other claim on that message — one message renders one view."""
        self.release_message(chat_id, message_id)
        self._timer_screens[(chat_id, message_id)] = claim

    def untrack_timer_screen(self, chat_id: int, message_id: int) -> None:
        """Release the claim on a message that has been rendered into something else."""
        self._timer_screens.pop((chat_id, message_id), None)

    def timer_screens(self) -> list[tuple[int, int, TimerClaim]]:
        """Every message showing a Timers screen, with the screen it shows."""
        return [
            (chat_id, message_id, claim)
            for (chat_id, message_id), claim in self._timer_screens.items()
        ]

    # --- a message nothing re-renders --------------------------------------------------

    def release_message(self, chat_id: int, message_id: int) -> None:
        """Drop every claim on the message: it now shows a view no frame re-renders — the Home hub.
        A claim left standing would edit its own view back over it on the next frame."""
        self.untrack_list_message(chat_id, message_id)
        self._untrack_env_claims(chat_id, message_id)
        self.untrack_session_screen(chat_id, message_id)
        self.untrack_timer_screen(chat_id, message_id)
