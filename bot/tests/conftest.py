"""Shared fixtures + fakes for the bot tests.

The Telegram boundary is exercised **in-process** (PTB's recommended test style): a real
:class:`~telegram.Update` is driven through the real handler pipeline
(``application.process_update``) and we assert on the outbound API payloads captured at the
transport layer by :class:`RecordingRequest`. Only the network is stubbed — the handler
routing, auth gate, and conversation state all run for real.

The controller boundary stays a hand-rolled :class:`FakeController` (surface ① is a
boundary we own and spec; its request shaping is contract-tested separately in
``test_controller_client``). That is **not** the kind of mock we removed — it stands in for
a controller without dragging in its k8s deps.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

import pytest
from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    MessageOriginUser,
    PhotoSize,
    Update,
    User,
)
from telegram.error import BadRequest
from telegram.ext import Application
from telegram.request import BaseRequest, RequestData

from kubecoder_bot.config import Settings
from kubecoder_bot.context import BotContext, build_application
from kubecoder_bot.controller_client import ControllerError
from kubecoder_bot.events import EventRenderer
from kubecoder_bot.sessions import SessionSets
from kubecoder_bot.state import BotState, Live
from kubecoder_bot.stream import FleetSubscriber
from kubecoder_bot.timers import TimerSet
from kubecoder_contracts import (
    AgentNotification,
    Capabilities,
    CapacityExemptCapability,
    ClientItem,
    ClientSource,
    CodeTunnelCapability,
    ControllerAddress,
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    Endpoints,
    Environment,
    EnvironmentGone,
    EnvironmentListResponse,
    EnvironmentSessions,
    EnvIssue,
    EnvMode,
    EnvStatus,
    FleetAdminCapability,
    GithubCapability,
    GithubLevel,
    IssueSeverity,
    PendingClientEnrollment,
    PodInfo,
    Port,
    PortType,
    Problem,
    RepoCleanupResult,
    RepoItem,
    SambaCapability,
    ScoredRepoItem,
    SessionMode,
    SessionOpResult,
    SessionState,
    SessionView,
    SetupStatus,
    SetupStep,
    SetupStepStatus,
    SshdCapability,
    Storage,
    Timer,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerGone,
    TimerJudgedEnvironment,
    TimerRunning,
    TimerSuccess,
    TunnelStatus,
)

CHAT_ID = 4242
OTHER_CHAT_ID = 9999
# The alerts chat the default settings name: a chat of its own, in no UI list, so a test proves an
# alert lands there and nowhere else. A test that wants one chat in both roles says so.
ALERT_CHAT_ID = -5151
# The message_id the transport's canned answer reports for the FIRST sendMessage: fresh sends
# consume sequential ids starting here (the k-th *recorded* send answers SENT_MESSAGE_ID + k - 1),
# and an editMessageText echoes the id it targeted. Sequential ids are what let a test tell a
# flow's fresh-sent messages apart — the keyboard carrier and the view sent below it — and prove
# which one became the live message.
SENT_MESSAGE_ID = 1
TOKEN = "123456:TEST-TOKEN"  # dummy; RecordingRequest intercepts the transport
# What the chart renders from the controller's externalBaseUrl onto the bot's Deployment.
MANUAL_URL = "https://kubecoder-dev.home/help/"
_UPDATE_IDS = itertools.count(1)
_DATE = datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC)


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "bot_token": TOKEN,
        "controller_url": "http://controller:8080",
        "client_token": "api-token",
        "manual_url": MANUAL_URL,
        "allowed_chat_ids": frozenset({CHAT_ID}),
        "alert_chat_ids": frozenset({ALERT_CHAT_ID}),
    }
    base.update(overrides)
    return Settings(**base)


# --- the recording transport (the only thing stubbed) -----------------------------------


@dataclass
class HeldMessage:
    """One message a chat holds: the ``sendMessage`` / ``editMessageText`` payload that last wrote
    it, and whether it was sent carrying a reply keyboard — Telegram refuses every edit of such a
    message (#301)."""

    payload: dict
    reply_keyboard: bool

    @property
    def text(self) -> str:
        return self.payload.get("text", "")


class RecordingRequest(BaseRequest):
    """A :class:`~telegram.request.BaseRequest` that records every outbound Bot API call and
    answers with the minimal canned envelope the real ``Bot`` needs to parse a result. Each
    call is ``(endpoint, payload)`` where payload is the decoded request parameters — so
    ``reply_markup`` is already a nested dict of ``{text, callback_data}``. A ``sendMessage``
    answers with the next sequential message id (see ``SENT_MESSAGE_ID``); an
    ``editMessageText`` echoes the id it targeted, as Telegram does.

    It also models what each chat holds (:meth:`held`), applying sends, edits and deletes the way
    Telegram does: an edit of a message sent carrying a reply keyboard is refused with
    ``Message can't be edited``, and an edit or delete of a deleted message with ``... not
    found``. A message the bot never sent here — one a test taps, standing for a message from
    before the test — is taken to exist when it is first edited or deleted."""

    def __init__(
        self,
        fail_endpoints: frozenset[str] = frozenset(),
        bad_request: Callable[[str, dict], bool] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        # Sequential ids for the canned sendMessage answers (see SENT_MESSAGE_ID). Consumed at
        # RECORD time, not answer time, so the k-th recorded send always owns id
        # SENT_MESSAGE_ID + k - 1 even when a later check (fail_endpoints / bad_request) raises.
        self._send_ids = itertools.count(SENT_MESSAGE_ID)
        # Endpoints that should raise instead of answering (e.g. to prove a non-fatal startup
        # path) — the only thing stubbed is the network, so a transport raise is the faithful
        # way to simulate a Bot API call failing.
        self.fail_endpoints = fail_endpoints
        # An optional predicate ``(endpoint, payload) -> bool``: when it returns True the call
        # raises a Telegram ``BadRequest`` — the faithful way to simulate Telegram rejecting a
        # send (malformed HTML entities, over-length body) for the R2 degrade path. The call is
        # still recorded first, so a test can assert the rejected attempt was made.
        self.bad_request = bad_request
        # An optional async hook ``(endpoint, payload) -> None`` awaited MID-CALL — after the call
        # is recorded, before its canned answer returns. It exists to model the one thing source
        # order cannot: another coroutine running while a Telegram round-trip is in flight. The
        # fleet subscription dispatches its frames from its own task on this same loop, so a frame
        # genuinely interleaves with any ``await`` inside a handler — and a flow whose message
        # bookkeeping is only correct between awaits is a bug the non-interleaved harness cannot
        # see.
        self.on_request: Callable[[str, dict], Any] | None = None
        self._held: dict[int, dict[int, HeldMessage]] = {}
        self._deleted: set[tuple[int, int]] = set()

    @property
    def read_timeout(self) -> float | None:
        return None

    async def initialize(self) -> None:  # noqa: D401 — interface no-op
        pass

    async def shutdown(self) -> None:  # noqa: D401 — interface no-op
        pass

    async def do_request(
        self, url: str, method: str, request_data: RequestData | None = None, **_: Any
    ) -> tuple[int, bytes]:
        endpoint = url.rsplit("/", 1)[-1]
        payload = dict(request_data.parameters) if request_data else {}
        self.calls.append((endpoint, payload))
        message_id = next(self._send_ids) if endpoint == "sendMessage" else None
        if endpoint in self.fail_endpoints:
            raise RuntimeError(f"simulated {endpoint} failure")
        if self.bad_request is not None and self.bad_request(endpoint, payload):
            raise BadRequest(f"simulated {endpoint} bad request")
        self._apply(endpoint, payload, message_id)
        if self.on_request is not None:
            await self.on_request(endpoint, payload)
        body = {"ok": True, "result": self._canned(endpoint, payload, message_id)}
        return 200, json.dumps(body).encode()

    def _apply(self, endpoint: str, payload: dict, message_id: int | None) -> None:
        """What the call does to the chat it targets, as Telegram applies it — on arrival, so a
        call a hook interleaves lands after this one."""
        if endpoint not in ("sendMessage", "editMessageText", "deleteMessage"):
            return
        chat_id = payload["chat_id"]
        held = self._held.setdefault(chat_id, {})
        if endpoint == "sendMessage":
            held[message_id] = HeldMessage(
                payload, reply_keyboard=self.reply_keyboard(payload) is not None
            )
            return
        target = payload["message_id"]
        if (chat_id, target) in self._deleted:
            verb = "edit" if endpoint == "editMessageText" else "delete"
            raise BadRequest(f"Message to {verb} not found")
        if endpoint == "deleteMessage":
            held.pop(target, None)
            self._deleted.add((chat_id, target))
            return
        before = held.get(target)
        if before is not None and before.reply_keyboard:
            raise BadRequest("Message can't be edited")
        held[target] = HeldMessage(payload, reply_keyboard=False)

    def held(self, chat_id: int = CHAT_ID) -> dict[int, HeldMessage]:
        """The bot's messages ``chat_id`` holds, by id in the order the harness first saw each, as
        last written."""
        return dict(self._held.get(chat_id, {}))

    @staticmethod
    def _canned(endpoint: str, payload: dict, message_id: int | None) -> Any:
        if endpoint == "getMe":
            return {"id": 1, "is_bot": True, "first_name": "KubeCoder", "username": "kubecoder_bot"}
        if endpoint == "sendMessage":
            return {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": payload.get("chat_id", 0), "type": "private"},
                "text": payload.get("text", ""),
            }
        if endpoint == "editMessageText":
            return {
                "message_id": payload["message_id"],
                "date": 0,
                "chat": {"id": payload.get("chat_id", 0), "type": "private"},
                "text": payload.get("text", ""),
            }
        return True

    # --- assertion helpers -------------------------------------------------------------

    @property
    def endpoints(self) -> list[str]:
        return [endpoint for endpoint, _ in self.calls]

    def of(self, endpoint: str) -> list[dict]:
        return [payload for ep, payload in self.calls if ep == endpoint]

    @property
    def sends(self) -> list[dict]:
        """Every sendMessage + editMessageText payload, in order."""
        return [p for ep, p in self.calls if ep in ("sendMessage", "editMessageText")]

    @property
    def answers(self) -> list[dict]:
        return self.of("answerCallbackQuery")

    def last_text(self) -> str:
        return self.sends[-1]["text"]

    def _markup(self, payload: dict) -> list[list[dict]]:
        return (payload.get("reply_markup") or {}).get("inline_keyboard", [])

    def last_callback_data(self) -> list[str]:
        rows = self._markup(self.sends[-1])
        return [b["callback_data"] for row in rows for b in row if "callback_data" in b]

    def last_button_text(self) -> list[str]:
        rows = self._markup(self.sends[-1])
        return [b["text"] for row in rows for b in row]

    @staticmethod
    def reply_keyboard(payload: dict) -> dict | None:
        """The payload's reply_markup if it is a *reply* keyboard (serialized with a ``keyboard``
        key + the persistence flags), else ``None``. A ReplyKeyboardMarkup and an
        InlineKeyboardMarkup are distinguished by ``keyboard`` vs ``inline_keyboard``."""
        markup = payload.get("reply_markup") or {}
        return markup if "keyboard" in markup else None

    def last_reply_keyboard(self) -> dict | None:
        return self.reply_keyboard(self.sends[-1])

    @staticmethod
    def buttons_of(payload: dict) -> list[dict]:
        """Every button the payload carries, whichever markup kind it is — empty when the message
        has no tappable control at all."""
        markup = payload.get("reply_markup") or {}
        rows = markup.get("inline_keyboard") or markup.get("keyboard") or []
        return [b for row in rows for b in row]


# --- in-process driver ------------------------------------------------------------------


class FakeClock:
    """The clock and sleep the stream's repaints are paced by: a sleep advances the clock by what it
    was asked for at once, and records it. A test that sets ``gate`` holds every sleep until it sets
    the event, so a deferred repaint stays deferred while the test acts."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.gate: asyncio.Event | None = None

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.gate is not None:
            await self.gate.wait()
        self.now += seconds
        await asyncio.sleep(0)


def make_renderer(
    app: Application,
    state: BotState,
    settings: Settings,
    controller: FakeController,
    session_sets: SessionSets,
    timers: TimerSet,
    clock: FakeClock,
) -> EventRenderer:
    return EventRenderer(  # type: ignore[arg-type]
        app, state, settings, controller, session_sets, timers, clock=clock, sleep=clock.sleep
    )


@dataclass
class Driver:
    """Drives real updates through the application and exposes the captured transport.

    Every frame helper settles: it returns once the repaints the frame scheduled have landed. A
    test that delivers frames back to back without that — the coalescing — calls the renderer's
    entry points itself and then :meth:`settle`. A frame delivered from inside a handler's
    Telegram call must not settle: the repaint waits for the lock that handler holds."""

    app: Application
    rec: RecordingRequest
    controller: FakeController
    state: BotState
    settings: Settings
    events: EventRenderer
    session_sets: SessionSets
    timers: TimerSet
    clock: FakeClock

    async def settle(self) -> None:
        """Wait until no repaint is pending in any chat."""
        while tasks := [chat.repaint for _, chat in self.state.chats() if chat.repaint]:
            await asyncio.gather(*tasks)

    def live(self, chat_id: int = CHAT_ID) -> Live | None:
        """The chat's live message and the view it shows."""
        return self.state.live(chat_id)

    async def message(
        self,
        text: str,
        *,
        chat_id: int = CHAT_ID,
        chat_type: str = "private",
        user_id: int | None = None,
    ) -> None:
        """A message typed into ``chat_id`` by ``user_id`` — the chat's own id unless given, which
        is who sends in a private chat; a group needs the member named."""
        await self.app.process_update(
            _message_update(
                self.app.bot, text, chat_id=chat_id, chat_type=chat_type, user_id=user_id
            )
        )

    async def photo(self, *, chat_id: int = CHAT_ID) -> None:
        """A message carrying no text at all — the class a sticker, voice note, document or
        location shares with it."""
        await self.app.process_update(
            _message_update(self.app.bot, None, chat_id=chat_id, photo=True)
        )

    async def edited(self, text: str, *, chat_id: int = CHAT_ID) -> None:
        """The operator editing a message already in the chat, rather than sending a new one."""
        await self.app.process_update(_edited_message_update(self.app.bot, text, chat_id=chat_id))

    async def forwarded(self, text: str, *, chat_id: int = CHAT_ID) -> None:
        """A message forwarded into the chat. It carries ``.text`` like any typed line, so its
        ``forward_origin`` is the only thing that tells them apart."""
        await self.app.process_update(
            _message_update(self.app.bot, text, chat_id=chat_id, forwarded=True)
        )

    async def tap(
        self,
        data: str,
        *,
        message_id: int = 50,
        chat_id: int = CHAT_ID,
        chat_type: str = "private",
        user_id: int | None = None,
        on: dict | None = None,
    ) -> None:
        """A tap on a button carrying ``data``, by ``user_id`` — the chat's own id unless given, as
        in a private chat. ``on`` is the recorded ``sendMessage`` / ``editMessageText`` payload of
        the message the button sits on: the callback then carries that message's text, entities
        and keyboard, as Telegram delivers them. Without it the message carries no content."""
        await self.app.process_update(
            _callback_update(
                self.app.bot,
                data,
                message_id=message_id,
                chat_id=chat_id,
                chat_type=chat_type,
                user_id=user_id,
                on=on,
            )
        )

    async def state_frame(self, env: Environment) -> None:
        """Deliver one ``state`` frame to the renderer — what the fleet subscription does with the
        whole ``Environment`` the controller pushes when that env changes."""
        await self.events.handle_state(env)
        await self.settle()

    async def gone_frame(self, env_id: str) -> None:
        """Deliver one ``gone`` frame — the env departed; the frame carries its id and nothing
        else."""
        await self.events.handle_gone(env_id)
        await self.settle()

    async def sessions_frame(self, env_id: str, sessions: list[SessionView]) -> None:
        """Deliver one ``sessions`` frame — the env's whole Claude Code session set, which is the
        ONLY way the bot learns it. A Sessions list live on that env repaints from it."""
        await self.events.handle_sessions(
            EnvironmentSessions(env_id=env_id, sessions=list(sessions))
        )
        await self.settle()

    async def notification_frame(self, env_id: str, message: str) -> None:
        """Deliver one ``notification`` frame — an agent's message to a human."""
        await self.events.handle_notification(AgentNotification(env_id=env_id, message=message))
        await self.settle()

    async def timer_frame(self, timer: Timer) -> None:
        """Deliver one ``timer`` frame — the whole timer, pushed on its creation and every later
        write, and once per timer on connect."""
        await self.events.handle_timer(timer)
        await self.settle()

    async def timer_gone_frame(self, timer_id: str) -> None:
        """Deliver one ``timer-gone`` frame — the timer was deleted."""
        await self.events.handle_timer_gone(timer_id)
        await self.settle()

    async def seed(self, *envs: Environment, unprojectable: list[str] | None = None) -> None:
        """Seed the fleet the bot holds through its production entry point — the startup fetch.
        The envs become the controller's answer to ``list_environments`` too, so a handler that
        renders the list afterwards sees the same fleet the bot adopted. Seeding is silent: what
        it establishes is the baseline the announcements later in the test are observed against.

        ``unprojectable`` is the fetch's second class — env-ids present on the share whose
        projection faulted, which the fetch carries no state for."""
        self.controller.list_result = list(envs)
        self.controller.unprojectable = list(unprojectable or [])
        await self.events.seed()
        await self.settle()


def drive(
    controller: FakeController,
    body,
    *,
    settings: Settings | None = None,
    rec: RecordingRequest | None = None,
) -> None:
    """Run an async test ``body(driver)`` against a freshly-built, initialised application. Pass a
    pre-built ``rec`` (e.g. one with ``fail_endpoints`` or a ``bad_request`` predicate) to drive a
    transport-failure / Telegram-rejection path."""

    async def _run() -> None:
        async with bot_app(controller, settings=settings, rec=rec) as driver:
            await body(driver)

    asyncio.run(_run())


@asynccontextmanager
async def bot_app(
    controller: FakeController,
    *,
    settings: Settings | None = None,
    rec: RecordingRequest | None = None,
) -> AsyncIterator[Driver]:
    settings = settings or make_settings()
    state = BotState()
    rec = rec or RecordingRequest()
    session_sets = SessionSets()
    timers = TimerSet()
    clock = FakeClock()
    app = build_application(  # type: ignore[arg-type]
        settings, controller, state, session_sets, timers, request=rec
    )
    events = make_renderer(app, state, settings, controller, session_sets, timers, clock)
    await app.initialize()
    try:
        yield Driver(
            app=app,
            rec=rec,
            controller=controller,
            state=state,
            settings=settings,
            events=events,
            session_sets=session_sets,
            timers=timers,
            clock=clock,
        )
    finally:
        await events.aclose()
        await app.shutdown()


# --- update builders --------------------------------------------------------------------


def _message(
    bot,
    text: str | None,
    *,
    chat_id: int = CHAT_ID,
    chat_type: str = "private",
    user_id: int | None = None,
    forwarded: bool = False,
    photo: bool = False,
) -> Message:
    """One inbound message. ``forwarded`` sets the ``forward_origin`` that ``filters.FORWARDED``
    reads; ``photo`` builds the text-less shape every ``filters.TEXT`` route declines."""
    chat = Chat(id=chat_id, type=chat_type)
    user = User(id=chat_id if user_id is None else user_id, is_bot=False, first_name="op")
    entities = None
    if text is not None and text.startswith("/"):
        entities = [
            MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(text.split()[0]))
        ]
    message = Message(
        message_id=next(_UPDATE_IDS),
        date=_DATE,
        chat=chat,
        from_user=user,
        text=text,
        entities=entities,
        forward_origin=(
            MessageOriginUser(
                date=_DATE, sender_user=User(id=99, is_bot=False, first_name="someone")
            )
            if forwarded
            else None
        ),
        photo=(
            [PhotoSize(file_id="ph", file_unique_id="ph-u", width=90, height=90)] if photo else None
        ),
    )
    message.set_bot(bot)
    return message


def _message_update(bot, text: str | None, **shape) -> Update:
    return Update(update_id=next(_UPDATE_IDS), message=_message(bot, text, **shape))


def _edited_message_update(bot, text: str, **shape) -> Update:
    """An in-place edit of a message already in the chat. Telegram delivers it under its own key,
    so ``update.message`` is ``None`` while ``update.effective_message`` is this message — which is
    what makes a ``MessageHandler`` claim it unless its filter says otherwise."""
    return Update(update_id=next(_UPDATE_IDS), edited_message=_message(bot, text, **shape))


class _TelegramHtml(HTMLParser):
    """What Telegram makes of a ``parse_mode=HTML`` text: the plain text and its entities, offsets
    and lengths in UTF-16 code units. A tag it does not know fails the test."""

    _KINDS = {
        "b": MessageEntity.BOLD,
        "i": MessageEntity.ITALIC,
        "u": MessageEntity.UNDERLINE,
        "s": MessageEntity.STRIKETHROUGH,
        "code": MessageEntity.CODE,
        "pre": MessageEntity.PRE,
        "a": MessageEntity.TEXT_LINK,
        "blockquote": MessageEntity.BLOCKQUOTE,
    }

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = ""
        self.entities: list[MessageEntity] = []
        self._open: list[tuple[str, int, str | None]] = []
        self.feed(source)
        self.close()
        assert not self._open, f"unclosed tags: {self._open}"
        self.entities.sort(key=lambda e: (e.offset, -e.length))

    def _offset(self) -> int:
        return len(self.text.encode("utf-16-le")) // 2

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open.append((tag, self._offset(), dict(attrs).get("href")))

    def handle_endtag(self, tag: str) -> None:
        name, start, href = self._open.pop()
        assert name == tag, f"<{name}> closed by </{tag}>"
        if self._offset() > start:
            self.entities.append(
                MessageEntity(self._KINDS[tag], start, self._offset() - start, url=href)
            )

    def handle_data(self, data: str) -> None:
        self.text += data


def _callback_update(
    bot,
    data: str,
    *,
    message_id: int = 50,
    chat_id: int = CHAT_ID,
    chat_type: str = "private",
    user_id: int | None = None,
    on: dict | None = None,
) -> Update:
    chat = Chat(id=chat_id, type=chat_type)
    user = User(id=chat_id if user_id is None else user_id, is_bot=False, first_name="op")
    content: dict[str, Any] = {}
    if on is not None:
        parsed = _TelegramHtml(on["text"])
        content = {
            "text": parsed.text,
            "entities": parsed.entities,
            "reply_markup": (
                InlineKeyboardMarkup.de_json(on["reply_markup"], bot)
                if on.get("reply_markup")
                else None
            ),
        }
    message = Message(message_id=message_id, date=_DATE, chat=chat, **content)
    message.set_bot(bot)
    query = CallbackQuery(id="q-1", from_user=user, chat_instance="ci", data=data, message=message)
    query.set_bot(bot)
    return Update(update_id=next(_UPDATE_IDS), callback_query=query)


# --- canned controller objects ----------------------------------------------------------


def make_env(
    env_id: str = "pvginkel-designassistant-a3efb1",
    repo: str = "pvginkel/DesignAssistant",
    status: EnvStatus = EnvStatus.running,
    *,
    name: str | None = None,
    ports: list[Port] | None = None,
    # The env's VS Code tunnel (slice 171). `tunnel_enabled` is deployment-wide and defaults to
    # True — the shape every existing render test means, a deployment that composes tunnels; pass
    # False to build an env from a deployment that composes none.
    tunnel_enabled: bool = True,
    tunnel_state: str = "inactive",
    tunnel_url: str | None = None,
    # The env's one error/warning channel (D165) and the actionability its entries deliberately do
    # not carry. `issues` is always present on the wire and defaults to the healthy `[]`;
    # `cleanup_pending` is what the proactive broadcast triggers on.
    issues: list[EnvIssue] | None = None,
    cleanup_pending: bool = False,
    # Deployment-wide samba signal (D139). Defaults to enabled because that is what the deployed
    # config does today (the chart ships a samba block), so the render tests keep exercising the
    # SMB share line; pass False to build an env from a samba-less deployment.
    samba_enabled: bool = True,
    # The env's ssh transport (slice 170). Defaults to the shape a deployment without the
    # transport projects — `enabled=False`, `disabled`, no url — so an existing render test means
    # what it always did; a test that wants the Open button passes the surfaced `ssh/open` url,
    # which the controller projects only while the in-pod sshd is up.
    sshd_enabled: bool = False,
    sshd_state: str = "disabled",
    sshd_url: str | None = None,
    # The controller-derived `Open in Headlamp` redirect link (D171). Defaults to None — the state
    # a controller with no `headlampLogsUrl` configured projects — so a test that wants the link
    # puts it on the snapshot, which is the only place the bot can get one.
    logs_url: str | None = None,
    # The env's declared mode (D205). Defaults to `normal` — the shape every existing render test
    # means — so a test that wants the recovery banner asks for it explicitly.
    mode: EnvMode = EnvMode.normal,
    # Is the advisory setup sequence still running? Defaults to False — a settled env, which is
    # what every existing render test means.
    setup_running: bool = False,
) -> Environment:
    return Environment(
        env_id=env_id,
        name=name,
        repo=repo,
        ref="develop",
        repos=[
            DeclaredRepo(
                url=f"https://github.com/{repo}.git",
                dir=f"/work/{repo.split('/')[-1]}",
                shared=False,
                ref="develop",
            )
        ],
        profile="claude-dev",
        status=status,
        mode=mode,
        capabilities=Capabilities(
            capacity_exempt=CapacityExemptCapability(enabled=False),
            code_tunnel=CodeTunnelCapability(
                enabled=tunnel_enabled, state=tunnel_state, url=tunnel_url
            ),
            editor=EditorCapability(
                state=EditorCapabilityState.none,
                address=None,
                base_path=f"/code/{env_id}",
                opens=None,
            ),
            fleet_admin=FleetAdminCapability(enabled=False),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=samba_enabled),
            sshd=SshdCapability(enabled=sshd_enabled, state=sshd_state, url=sshd_url),
        ),
        ports=ports if ports is not None else [],
        endpoints=Endpoints(
            host=f"{env_id}.home", dns_name=f"{env_id}.home", loadBalancerIP="192.0.2.37"
        ),
        logs_url=logs_url,
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zfs/{env_id}"),
        issues=issues if issues is not None else [],
        cleanup_pending=cleanup_pending,
        setup_running=setup_running,
        created_at=datetime(2026, 6, 16, 18, 24, 55, tzinfo=UTC),
        updated_at=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
        last_env_activity=None,
        managed_by=None,
    )


def env_issue(
    severity: IssueSeverity = IssueSeverity.warning,
    title: str = "Pod restarted",
    detail: str | None = None,
    time: datetime | None = None,
) -> EnvIssue:
    """One entry of the env's error/warning channel (D165). Pure prose — no ``kind``, no id, no
    discriminator — so a test that wants a *different* issue changes only the wording."""
    return EnvIssue(severity=severity, title=title, detail=detail, time=time)


def dead_weight_issue(repos: str = "pvginkel/Shared") -> EnvIssue:
    """The dead-weight warning as the controller words it (``store.py``'s ``_DEAD_WEIGHT_TITLE`` +
    its surface-neutral prose). It is the entry the proactive broadcast is about, but nothing in the
    bot recognises it as such — it renders through the same generic path as every other entry, and
    the ``cleanup_pending`` flag beside it is what carries the action. The prose names no control
    precisely because this path also renders on the env card, which carries no Clean up button."""
    return env_issue(
        IssueSeverity.warning,
        "Leftover repository copies",
        f"Left over and no longer used: {repos}. Cleaning up this environment removes them.",
    )


def ready_env(env_id: str = "pvginkel-designassistant-a3efb1") -> Environment:
    return make_env(
        env_id,
        status=EnvStatus.running,
        ports=[Port(name="web", port=5000, type=PortType.http, url=f"http://{env_id}.home:5000")],
    )


def restarted_env(
    env_id: str = "pvginkel-designassistant-a3efb1",
    *,
    reason: str = "OOMKilled",
    exit_code: int | None = 137,
) -> Environment:
    """A running env that has just restarted involuntarily, as the controller projects it: the
    reason and exit code on ``PodInfo`` — the two structured fields the restart broadcast reads, and
    the only place a restart is reported. The channel stays empty: a restart files no issue (#349),
    so nothing about it lingers on the card."""
    return make_env(
        env_id,
        status=EnvStatus.running,
    ).model_copy(
        update={
            "pod": PodInfo(
                phase="Running",
                ready=True,
                restart_reason=reason,
                restart_exit_code=exit_code,
            )
        }
    )


def failed_setup_env(
    env_id: str = "e-1", *, status: EnvStatus = EnvStatus.running, logs_url: str | None = None
) -> Environment:
    """An env whose advisory setup overall FAILED (one failed step), for the Headlamp-link tests.
    ``status`` is independent of the failed setup — a running env can carry a failed setup (an
    advisory-setup failure does not kill the pod), which is exactly the status-independent case.
    ``logs_url`` is the controller-derived redirect link the failed block renders; the bot has no
    other source for it, so a test that expects the link passes one here."""
    return make_env(env_id, status=status, logs_url=logs_url).model_copy(
        update={
            "setup": SetupStatus(
                overall=SetupStepStatus.failed,
                steps=[
                    SetupStep(
                        name="setup-1",
                        command="pip install thing",
                        status=SetupStepStatus.failed,
                        output_tail="ERR: no thing",
                    )
                ],
            )
        }
    )


def make_session(
    name: str = "claude",
    *,
    state: SessionState = SessionState.running,
    mode: SessionMode = SessionMode.interactive,
    cwd: str = "DesignAssistant",
    last_activity_at: datetime = _DATE,
    title: str | None = None,
    working: bool = False,
) -> SessionView:
    return SessionView(
        name=name,
        # The wire field is required and never empty; an untitled session carries its name (R4).
        title=title or name,
        state=state,
        mode=mode,
        cwd=cwd,
        last_activity_at=last_activity_at,
        working=working,
    )


def make_client(name: str = "vscode-laptop", *, source: ClientSource = ClientSource.minted):
    return ClientItem(name=name, source=source)


def make_enrollment(
    name: str = "vscode-laptop",
    *,
    request_id: str = "Jx7q2fL0aQ9vBn3wRt8sYz",
    verification_code: str = "418293",
    replaces_existing: bool = False,
) -> PendingClientEnrollment:
    """One parked enrollment request as the ``enrollment`` frame carries it (187). The default
    ``request_id`` is 22 characters — what ``secrets.token_urlsafe(16)`` produces, the controller's
    own width — so a test addressing a button with it exercises the real callback_data size."""
    return PendingClientEnrollment(
        request_id=request_id,
        name=name,
        verification_code=verification_code,
        replaces_existing=replaces_existing,
    )


_TIMER_AT = datetime(2026, 9, 19, 1, 0, tzinfo=UTC)


def make_timer(
    timer_id: str = "3f9a1c2e",
    *,
    title: str = "Nightly triage",
    repo: str = "KubeCoderApp/KubeCoder",
    next_run_at: datetime | None = _TIMER_AT,
    running: TimerRunning | None = None,
    last_success: TimerSuccess | None = None,
    last_failure: TimerFailure | None = None,
    last_forced_stop: TimerForcedStop | None = None,
) -> Timer:
    """A cron timer as the controller pushes it — ``0 3 * * *`` read in Amsterdam, next due at
    03:00 there — never run unless a record is passed. A one-off is :func:`make_one_off`."""
    return Timer(
        timer_id=timer_id,
        repo=repo,
        title=title,
        prompt="Triage the open issues.",
        cron="0 3 * * *",
        timezone="Europe/Amsterdam",
        created_at=_TIMER_AT,
        next_run_at=next_run_at,
        running=running,
        last_success=last_success,
        last_failure=last_failure,
        last_forced_stop=last_forced_stop,
        failed_runs=None,
        retry_at=None,
        in_error=False,
    )


def make_one_off(
    timer_id: str = "3f9a1c2e",
    *,
    title: str = "Nightly triage",
    failed_runs: int | None = None,
    retry_at: datetime | None = None,
    running: TimerRunning | None = None,
    last_success: TimerSuccess | None = None,
    last_failure: TimerFailure | None = None,
) -> Timer:
    """A one-off whose ``at`` occurrence is consumed, as the controller pushes it: its
    ``nextRunAt`` is the pending retry's time (``retry_at``), and it is in the error state exactly
    when ``failed_runs`` is 4."""
    timer = make_timer(
        timer_id,
        title=title,
        next_run_at=retry_at,
        running=running,
        last_success=last_success,
        last_failure=last_failure,
    )
    return timer.model_copy(
        update={
            "cron": None,
            "at": _TIMER_AT,
            "failed_runs": failed_runs,
            "retry_at": retry_at,
            "in_error": failed_runs == 4,
        }
    )


def timer_forced_stop(
    sessions_ended: list[str] | None = None,
    *,
    env_id: str = "e-1",
    stopped_at: datetime = _TIMER_AT,
) -> TimerForcedStop:
    """A ``lastForcedStop`` record; ``sessions_ended`` ``None``: they could not be listed."""
    return TimerForcedStop(stopped_at=stopped_at, env_id=env_id, sessions_ended=sessions_ended)


def timer_running(env_id: str | None = None) -> TimerRunning:
    """A run in flight, begun at the fixture's instant; ``env_id`` once the run has picked one."""
    return TimerRunning(
        scheduled_for=_TIMER_AT, started_at=_TIMER_AT, env_id=env_id, started_environment=False
    )


def timer_failure(
    reason: TimerFailureReason = TimerFailureReason.in_use,
    *,
    env_id: str | None = None,
    judged: list[tuple[str, str]] | None = None,
    ended_at: datetime = _TIMER_AT,
) -> TimerFailure:
    """A ``lastFailure`` record, its outcome the one the contract pairs with ``reason``;
    ``judged`` is ``(env_id, detail)`` pairs."""
    skips = {
        TimerFailureReason.in_use,
        TimerFailureReason.no_environment,
        TimerFailureReason.no_capacity,
    }
    return TimerFailure(
        scheduled_for=_TIMER_AT,
        started_at=_TIMER_AT,
        ended_at=ended_at,
        outcome=TimerFailureOutcome.skipped if reason in skips else TimerFailureOutcome.failed,
        reason=reason,
        env_id=env_id,
        judged=[TimerJudgedEnvironment(env_id=e, detail=d) for e, d in judged or []],
    )


def timer_success(env_id: str = "e-1", *, ended_at: datetime = _TIMER_AT) -> TimerSuccess:
    return TimerSuccess(
        scheduled_for=_TIMER_AT,
        started_at=_TIMER_AT,
        ended_at=ended_at,
        env_id=env_id,
        session_name="claude-3",
        result="Triaged four issues.",
    )


def admission_error() -> ControllerError:
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=5,
        overflowEnvironments=0,
        exemptEnvironments=0,
        overflowSlots=0,
        maxEnvironments=5,
    )
    return ControllerError(409, problem)


def controller_down_error() -> ControllerError:
    """The synthesised refusal the real ``ControllerClient`` raises when the controller is
    unreachable / timed out (R1) — an ``httpx`` transport failure wrapped into a ``ControllerError``
    (see ``ControllerClient._transport_error``). Handler-side tests inject this via ``raise_on`` to
    prove the controller-down path surfaces operator-visible feedback."""
    problem = Problem(
        type="controller-unreachable",
        title="Controller unreachable",
        status=503,
        detail="Couldn't reach the controller — please try again in a moment.",
    )
    return ControllerError(503, problem)


def name_conflict_error() -> ControllerError:
    """A ``409 name-conflict`` raised by rename when the chosen display name is already used by
    another env (BT-09) — the literal ``name-conflict`` type slug the bot branches on."""
    problem = Problem(
        type="name-conflict",
        title="Name already in use",
        status=409,
        detail="another environment already uses that name",
    )
    return ControllerError(409, problem)


def repo_cleanup_conflict_error() -> ControllerError:
    """The ``409`` the bulk repo cleanup returns when at least one reported copy has an on-disk
    location the controller refuses to delete — rendered inline via the generic refusal path (not
    special-cased). The refusal is per copy, not a rollback, so the detail carries both counts."""
    problem = Problem(
        type="conflict",
        title="Some copies were left in place",
        status=409,
        detail="removed 1 of 2 copies; 1 was left in place",
    )
    return ControllerError(409, problem)


def timer_in_flight_error(timer_id: str = "3f9a1c2e") -> ControllerError:
    """The ``409`` run now answers while the timer's run is in flight."""
    problem = Problem(
        type="conflict",
        title=f"timer {timer_id!r} has a run in flight",
        status=409,
        detail="the run scheduled for 2026-09-19T01:00:00+00:00",
    )
    return ControllerError(409, problem)


def client_gone_error() -> ControllerError:
    """The ``404`` ``DELETE /clients/{name}`` answers when the store holds no record under the
    name — the credential was already revoked or replaced elsewhere, so the row the operator
    tapped no longer describes the store (187)."""
    problem = Problem(
        type="not-found",
        title="No such client",
        status=404,
        detail="no minted credential for client 'vscode-laptop'",
    )
    return ControllerError(404, problem)


def invalid_config_error() -> ControllerError:
    """The refusal restart answers on a faulty ``.kubecoder/config.yaml`` — a 422 whose TITLE and
    DETAIL together are the composition error, which is what the dev reads while the old pod is
    still running (slice 152, R9/R12)."""
    problem = Problem(
        type="validation-error",
        title=".kubecoder/config.yaml is invalid",
        status=422,
        detail="ports.0.port: input should be a valid integer",
    )
    return ControllerError(422, problem)


def repo_item(repo: str) -> RepoItem:
    owner, name = repo.split("/")
    return RepoItem(repo=repo, namespace=owner, name=name)


def scored(repo: str, distance: int) -> ScoredRepoItem:
    owner, name = repo.split("/")
    return ScoredRepoItem(repo=repo, namespace=owner, name=name, distance=distance)


# --- the controller fake ----------------------------------------------------------------


class FakeController:
    """Canned controller responses; per-method overrides + injectable errors."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.recents: list[RepoItem] = []
        self.matches: list[ScoredRepoItem] = []
        self.list_result: list[Environment] = []
        # The fleet route's second class: env-ids present on the share whose projection faulted.
        self.unprojectable: list[str] = []
        self.by_id: dict[str, Environment] = {}
        self.create_result: Environment | None = None
        self.tunnel: TunnelStatus | None = None
        self.cwds: list[str] = []
        self.session_op: SessionOpResult | None = None
        # The named surface-① clients GET /clients answers with — both halves, each saying which
        # it is, since only a minted record is revocable (187).
        self.clients: list[ClientItem] = []
        # The enrollment request ids that have already been answered. The real approve/deny routes
        # resolve a request exactly once and answer 404 after — so the fake burns each id it
        # resolves, and a test seeds this to model a request answered elsewhere or expired (187).
        self.resolved_enrollments: set[str] = set()
        self.capacity_view: Any = None
        # What KubeCoder itself is reached at. The bot asks only where its settings hold no manual
        # address; None is a KubeCoder that has none yet.
        self.base_url: str | None = None
        self.delete_returns: Environment | None = None
        # The env cleanup_repo returns (the updated snapshot: the cleaned copies no longer
        # reported, so no dead-weight issue and no cleanup pending).
        self.cleanup_returns: RepoCleanupResult | None = None
        # The env rename_environment returns; defaults to echoing the requested name (see below).
        self.rename_returns: Environment | None = None
        self.raise_on: dict[str, ControllerError] = {}
        # Optional observer fired with each call tuple at the instant it is made, BEFORE the canned
        # answer. It exists to make interleaving assertable: ``calls`` and the transport's ``calls``
        # are two separate ordered logs, so neither alone shows what had already been sent to
        # Telegram when the controller was called. A test that cares (nothing sent ahead of a typed
        # flow's call) sets this to snapshot the transport mid-flight.
        self.on_call: Callable[[tuple], None] | None = None

    def _record(self, call: tuple) -> None:
        self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)

    def _guard(self, name: str) -> None:
        self._record((name,))
        if name in self.raise_on:
            raise self.raise_on[name]

    async def recent_repos(self) -> list[RepoItem]:
        self._guard("recent_repos")
        return list(self.recents)

    async def search_repos(self, q: str) -> list[ScoredRepoItem]:
        self._record(("search_repos", q))
        if "search_repos" in self.raise_on:
            raise self.raise_on["search_repos"]
        return list(self.matches)

    async def create_environment(self, repo: str) -> Environment:
        self._record(("create_environment", repo))
        if "create_environment" in self.raise_on:
            raise self.raise_on["create_environment"]
        return self.create_result or make_env(repo=repo, status=EnvStatus.provisioning)

    async def list_environments(
        self, status: Any = None, repo: str | None = None
    ) -> EnvironmentListResponse:
        self._guard("list_environments")
        return EnvironmentListResponse(
            items=list(self.list_result), unprojectable=list(self.unprojectable)
        )

    async def get_environment(self, env_id: str) -> Environment:
        self._record(("get_environment", env_id))
        if "get_environment" in self.raise_on:
            raise self.raise_on["get_environment"]
        return self.by_id[env_id]

    async def stop_environment(self, env_id: str) -> Environment:
        self._record(("stop_environment", env_id))
        if "stop_environment" in self.raise_on:
            raise self.raise_on["stop_environment"]
        return make_env(env_id, status=EnvStatus.stopping)

    async def kill_environment(self, env_id: str) -> Environment:
        self._record(("kill_environment", env_id))
        if "kill_environment" in self.raise_on:
            raise self.raise_on["kill_environment"]
        # Kill force-deletes the pod with op=stop, so the re-rendered detail shows Stopping…
        return make_env(env_id, status=EnvStatus.stopping)

    async def start_environment(self, env_id: str) -> Environment:
        self._record(("start_environment", env_id))
        if "start_environment" in self.raise_on:
            raise self.raise_on["start_environment"]
        return make_env(env_id, status=EnvStatus.starting)

    async def reset_environment(self, env_id: str) -> Environment:
        self._record(("reset_environment", env_id))
        if "reset_environment" in self.raise_on:
            raise self.raise_on["reset_environment"]
        # The real reset sets op=start, so the re-rendered detail shows Starting… (mirrors start).
        return make_env(env_id, status=EnvStatus.starting)

    async def rename_environment(self, env_id: str, name: str) -> Environment:
        self._record(("rename_environment", env_id, name))
        if "rename_environment" in self.raise_on:
            raise self.raise_on["rename_environment"]
        if self.rename_returns is not None:
            return self.rename_returns
        # Echo the requested name (empty string → cleared → name=None, so the title falls back to
        # env_id, mirroring the controller's trim/clear) onto the env's own snapshot. The real
        # rename re-projects through `derive_status` and never moves the status, so the answer
        # carries the env's status rather than one the fake invents.
        return self.by_id[env_id].model_copy(update={"name": name or None})

    async def delete_environment(self, env_id: str) -> Environment | None:
        self._record(("delete_environment", env_id))
        if "delete_environment" in self.raise_on:
            raise self.raise_on["delete_environment"]
        return self.delete_returns

    async def start_tunnel(self, env_id: str) -> TunnelStatus:
        self._record(("start_tunnel", env_id))
        if "start_tunnel" in self.raise_on:
            raise self.raise_on["start_tunnel"]
        assert self.tunnel is not None
        return self.tunnel

    async def list_session_cwds(self, env_id: str) -> list[str]:
        self._record(("list_session_cwds", env_id))
        if "list_session_cwds" in self.raise_on:
            raise self.raise_on["list_session_cwds"]
        return list(self.cwds)

    async def start_session(self, env_id: str, cwd: str | None = None) -> SessionOpResult:
        self._record(("start_session", env_id, cwd))
        if "start_session" in self.raise_on:
            raise self.raise_on["start_session"]
        assert self.session_op is not None
        return self.session_op

    async def stop_session(self, env_id: str, name: str) -> None:
        self._record(("stop_session", env_id, name))
        if "stop_session" in self.raise_on:
            raise self.raise_on["stop_session"]

    async def restart_environment(self, env_id: str) -> Environment:
        self._record(("restart_environment", env_id))
        if "restart_environment" in self.raise_on:
            raise self.raise_on["restart_environment"]
        # The real restart answers `start`'s pre-bring-up snapshot, and it reads `running`: the old
        # pod is only being deleted (pinned in the controller's test_api). The transition reaches
        # the card as stream frames, not in this body.
        return make_env(env_id, status=EnvStatus.running)

    async def cleanup_repo(self, env_id: str) -> RepoCleanupResult:
        self._record(("cleanup_repo", env_id))
        if "cleanup_repo" in self.raise_on:
            raise self.raise_on["cleanup_repo"]
        assert self.cleanup_returns is not None
        return self.cleanup_returns

    async def list_clients(self) -> list[ClientItem]:
        self._guard("list_clients")
        return list(self.clients)

    async def revoke_client(self, name: str) -> None:
        # The real route answers 204 and invents nothing, so neither does this: what the screen
        # shows next comes from the re-list the handler makes afterwards.
        self._record(("revoke_client", name))
        if "revoke_client" in self.raise_on:
            raise self.raise_on["revoke_client"]

    async def approve_enrollment(self, request_id: str) -> bool:
        self._record(("approve_enrollment", request_id))
        if "approve_enrollment" in self.raise_on:
            raise self.raise_on["approve_enrollment"]
        return self._resolve_enrollment(request_id)

    async def deny_enrollment(self, request_id: str) -> bool:
        self._record(("deny_enrollment", request_id))
        if "deny_enrollment" in self.raise_on:
            raise self.raise_on["deny_enrollment"]
        return self._resolve_enrollment(request_id)

    def _resolve_enrollment(self, request_id: str) -> bool:
        """One answer per request: the real client reports the route's 404 as ``False`` once the
        controller no longer holds the request pending, so the fake burns the id it resolves and
        every later answer of it reports the same."""
        if request_id in self.resolved_enrollments:
            return False
        self.resolved_enrollments.add(request_id)
        return True

    async def delete_timer(self, timer_id: str) -> None:
        # The real route answers 204 and pushes the departure on the stream; neither is modelled
        # here, so what a screen shows next comes from the frame a test delivers.
        self._record(("delete_timer", timer_id))
        if "delete_timer" in self.raise_on:
            raise self.raise_on["delete_timer"]

    async def run_timer(self, timer_id: str) -> Timer:
        self._record(("run_timer", timer_id))
        if "run_timer" in self.raise_on:
            raise self.raise_on["run_timer"]
        return make_timer(timer_id, running=timer_running())

    async def address(self) -> ControllerAddress:
        self._guard("address")
        return ControllerAddress(
            base_url=self.base_url,
            manual_url=None if self.base_url is None else f"{self.base_url}/help/",
        )

    async def capacity(self) -> Any:
        self._guard("capacity")
        return self.capacity_view


class FakeStream:
    """A scripted fleet stream: what the subscriber reads on each connect attempt.

    One positional entry per attempt — the SSE text lines that connect hands over, or an exception
    to raise instead of connecting; the last entry repeats for every further attempt, so a one-entry
    stream is a stream that always behaves the same way. ``park`` keeps a connect open after its
    lines, which is what a real stream does and what stops a lifespan test's subscriber from
    reconnecting; without it the lines end in EOF, which is how a reconnect is driven.

    The two :class:`threading.Event` fields are the signals a ``TestClient`` test — whose body runs
    on another thread — can wait on: ``dialed`` once a connect has been made, ``drained`` once every
    line of it has been consumed, which is past the seed the subscriber awaits before the first
    line and past the render of the last frame.
    """

    def __init__(self, *attempts: list[str] | BaseException, park: bool = False) -> None:
        self.attempts: list[list[str] | BaseException] = list(attempts) or [[]]
        self.park = park
        self.opens = 0
        self.dialed = threading.Event()
        self.drained = threading.Event()

    @asynccontextmanager
    async def open(self) -> AsyncIterator[AsyncIterator[str]]:
        attempt = self.attempts[min(self.opens, len(self.attempts) - 1)]
        self.opens += 1
        self.dialed.set()
        if isinstance(attempt, BaseException):
            raise attempt

        async def lines() -> AsyncIterator[str]:
            for line in attempt:
                yield line
            self.drained.set()
            if self.park:
                await asyncio.Event().wait()

        yield lines()


def sse_frame(kind: str, payload: str, *, frame_id: int | None = None) -> list[str]:
    """The SSE text lines one frame arrives as — what ``httpx``'s line iterator hands the
    subscriber, including the blank line that ends the frame."""
    lines = [f"event: {kind}"]
    if frame_id is not None:
        lines.append(f"id: {frame_id}")
    return [*lines, f"data: {payload}", ""]


def state_frame_lines(env: Environment) -> list[str]:
    return sse_frame("state", env.model_dump_json(by_alias=True))


def gone_frame_lines(env_id: str) -> list[str]:
    return sse_frame("gone", EnvironmentGone(env_id=env_id).model_dump_json(by_alias=True))


def notification_frame_lines(env_id: str, message: str, *, frame_id: int = 1) -> list[str]:
    payload = AgentNotification(env_id=env_id, message=message).model_dump_json(by_alias=True)
    return sse_frame("notification", payload, frame_id=frame_id)


def sessions_frame_lines(env_id: str, sessions: list[SessionView]) -> list[str]:
    payload = EnvironmentSessions(env_id=env_id, sessions=list(sessions))
    return sse_frame("sessions", payload.model_dump_json(by_alias=True))


def enrollment_frame_lines(request: PendingClientEnrollment) -> list[str]:
    """The ``enrollment`` frame — the one kind carrying no env and no ``id:`` (187)."""
    return sse_frame("enrollment", request.model_dump_json(by_alias=True))


def timer_frame_lines(timer: Timer) -> list[str]:
    return sse_frame("timer", timer.model_dump_json(by_alias=True))


def timer_gone_frame_lines(timer_id: str) -> list[str]:
    return sse_frame("timer-gone", TimerGone(timer_id=timer_id).model_dump_json(by_alias=True))


def make_app_context(
    controller: FakeController,
    *,
    settings: Settings | None = None,
    rec: RecordingRequest | None = None,
    stream: FakeStream | None = None,
) -> tuple[BotContext, RecordingRequest]:
    """A :class:`BotContext` wired with an Application that records its Telegram calls and a
    subscriber reading a scripted stream, for the lifespan tests under ``TestClient``.
    ``enable_polling=False`` so the lifespan initialises the bot (so frames can render) but never
    starts long-polling. Pass a pre-built ``rec`` (e.g. one with ``fail_endpoints``) to drive a
    transport-failure path, and a pre-built ``stream`` to script what the subscription reads."""
    settings = settings or make_settings()
    rec = rec or RecordingRequest()
    state = BotState()
    session_sets = SessionSets()
    timers = TimerSet()
    app = build_application(  # type: ignore[arg-type]
        settings, controller, state, session_sets, timers, request=rec
    )
    events = make_renderer(app, state, settings, controller, session_sets, timers, FakeClock())
    stream = stream or FakeStream(park=True)
    context = BotContext(
        settings=settings,
        controller=controller,  # type: ignore[arg-type]
        state=state,
        application=app,
        stream=FleetSubscriber(events, open_stream=stream.open),
        enable_polling=False,
        http_clients=[],
    )
    return context, rec


@pytest.fixture
def controller() -> FakeController:
    return FakeController()
