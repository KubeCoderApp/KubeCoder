"""The live message each UI chat holds (spec §3.4): which message is live, and which view it shows.

One fact per UI chat, in memory and disposable like everything else the bot holds (D024): a
restart starts every chat with none, and the next thing the operator taps or sends makes one. Every
handler render records it, and the stream asks it one question per frame — does the live view
depend on this? — and repaints the live message when it does (:mod:`kubecoder_bot.events`).

The fact also carries the per-chat bookkeeping both writers of the live message share: the lock
around "resolve the view, then write it", and the changes a deferred stream repaint has yet to
render.

The per-chat ``/create`` workflow state (whether a chat is awaiting a repo, and its repo
candidate list) lives in the PTB :class:`~telegram.ext.ConversationHandler` and
``context.chat_data`` — not here.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from enum import StrEnum

from .render import EnvList, RenderedMessage


class EnvScreen(StrEnum):
    """Which of an env's screens a view shows, and so what moves it.

    ``card`` follows the env's ``state`` frames. ``dialog`` — a lifecycle confirm, the rename
    prompt, the launch-folder picker (:class:`Dialog` says which) — is never repainted.
    ``sessions`` and ``headless`` follow the env's ``sessions`` frames, each its own half of the
    set. ``session`` is one session's detail or stop confirm: frozen, since each renders from what
    a list stashed. Every one of them backs out to the env list its card came from once the env is
    gone, and a ``session`` view also backs out to the list it came from once its session leaves
    the set."""

    card = "card"
    dialog = "dialog"
    sessions = "sessions"
    headless = "headless"
    session = "session"


class Dialog(StrEnum):
    """Which dialog a ``dialog`` screen shows, and on a ``session`` screen ``session_stop`` for the
    stop confirm rather than the detail: what a re-send of the view renders again."""

    stop = "stop"
    kill = "kill"
    delete = "delete"
    reset = "reset"
    restart = "restart"
    rename = "rename"
    launch = "launch"
    session_stop = "session_stop"


class TimerScreen(StrEnum):
    """Which of the Timers screens a view shows: the list of every project's timers, one timer's
    detail, or that detail's delete confirm."""

    listing = "listing"
    detail = "detail"
    confirm = "confirm"


@dataclass(frozen=True)
class EnvListView:
    """One of the two env lists."""

    which: EnvList


@dataclass(frozen=True)
class EnvView:
    """A screen of one env. ``origin`` is the env list its card's « Back returns to, which is where
    every screen of the env backs out to when the env is gone. A ``session`` screen names its
    session and the row ref it was reached by, which says the list it came from."""

    env_id: str
    origin: EnvList
    screen: EnvScreen
    ref: str = ""
    session: str = ""
    dialog: Dialog | None = None


@dataclass(frozen=True)
class TimersView:
    """A Timers screen. A detail or confirm names its timer and the ``<gentoken>:<index>`` row
    address its controls carry — what a repaint of it carries on (D146); the listing names
    neither."""

    screen: TimerScreen
    timer_id: str = ""
    token: str = ""
    index: str = ""


class ClientScreen(StrEnum):
    """Which of the Clients screens a view shows: the list, one client's detail, or its revoke
    confirm."""

    listing = "listing"
    detail = "detail"
    confirm = "confirm"


@dataclass(frozen=True)
class ClientsView:
    """A Clients screen. A detail or confirm names the ``<gentoken>:<index>`` row address its
    controls carry; the listing names neither. No frame moves one."""

    screen: ClientScreen
    token: str = ""
    index: str = ""


@dataclass(frozen=True)
class CreateView:
    """A screen of the create flow: the repo picker of candidate generation ``token``, or, naming
    a row ``index``, the confirm of that repo. No frame moves one."""

    token: str
    index: str = ""


@dataclass(frozen=True)
class StaticView:
    """A screen no frame moves and nothing parameterises: Home and Capacity."""

    screen: str


View = EnvListView | EnvView | TimersView | ClientsView | CreateView | StaticView

HOME = StaticView("home")
CAPACITY = StaticView("capacity")


@dataclass(frozen=True)
class Live:
    """A chat's live message, the view it shows, and what the bot last wrote to it without any
    banner — ``None`` when the bot made the message live without writing it."""

    message_id: int
    view: View
    rendered: RenderedMessage | None = field(default=None, compare=False)


class Feed(StrEnum):
    """The held state a stream frame moves: the fleet, an env's session set, or the timers."""

    env = "env"
    sessions = "sessions"
    timer = "timer"


@dataclass(frozen=True)
class Change:
    """What one frame changed, as a deferred repaint reads it: a feed and the env or timer it
    moved, or ``None`` for every subject on that feed."""

    feed: Feed
    subject: str | None = None


@dataclass(eq=False)
class ChatLive:
    """One UI chat's live message, and what its two writers share.

    ``lock`` is held across "resolve the view, then write the live message" by the handler path —
    the whole of a handler, so the controller read it renders from is inside it — and by the
    stream's repaint. Whichever writer goes second resolved later, so its write is the one that
    lands last.

    ``pending`` holds the changes the stream has marked and no repaint has rendered yet, and
    ``marks`` counts every change marked, so a handler can tell whether one landed while it held
    the lock. ``shown`` holds the pending changes a handler's write took over: the repaint renders
    none of them again, and still backs the view out on one whose subject is gone. ``repaint`` is
    the chat's deferred repaint task while one is scheduled, and ``repainted_at`` when the stream
    last wrote the live message."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    live: Live | None = None
    pending: set[Change] = field(default_factory=set)
    shown: set[Change] = field(default_factory=set)
    marks: int = 0
    repaint: asyncio.Task[None] | None = None
    repainted_at: float = -math.inf
    _marks_seen: int = 0
    _written: bool = False

    def begin_handler(self) -> None:
        """A handler took the lock: note the changes marked so far."""
        self._marks_seen = self.marks
        self._written = False

    def handler_wrote(self) -> None:
        """The handler holding the lock wrote the live message."""
        self._written = True

    def end_handler(self) -> None:
        """The handler is releasing the lock. When it wrote the live message and no change was
        marked while it ran, the pending changes were folded into the held state before it resolved
        its view: repainting that view from them lands nothing newer than the write, and an older
        one when the handler read the controller. They move to ``shown``, which still backs the
        view out — a view rendered from a stash or a dropped session set shows no departure. A
        change marked meanwhile stays pending, for the repaint to test against the view the handler
        left live."""
        if self._written and self.marks == self._marks_seen:
            self.shown |= self.pending
            self.pending.clear()


class BotState:
    """The live message of every UI chat the bot has written to since it started."""

    def __init__(self) -> None:
        self._chats: dict[int, ChatLive] = {}

    def chat(self, chat_id: int) -> ChatLive:
        return self._chats.setdefault(chat_id, ChatLive())

    def chats(self) -> list[tuple[int, ChatLive]]:
        return list(self._chats.items())

    def live(self, chat_id: int) -> Live | None:
        chat = self._chats.get(chat_id)
        return chat.live if chat is not None else None

    def show(
        self,
        chat_id: int,
        message_id: int,
        view: View,
        rendered: RenderedMessage | None = None,
    ) -> None:
        """Make ``message_id`` the chat's live message, showing ``view`` as ``rendered``."""
        self.chat(chat_id).live = Live(message_id, view, rendered)

    def origin(self, chat_id: int, message_id: int, env_id: str) -> EnvList:
        """The env list a screen of ``env_id`` rendered onto ``message_id`` returns to: the one the
        live view there names when it is a screen of that env, else the active list."""
        live = self.live(chat_id)
        if (
            live is not None
            and live.message_id == message_id
            and isinstance(live.view, EnvView)
            and live.view.env_id == env_id
        ):
            return live.view.origin
        return EnvList.active
