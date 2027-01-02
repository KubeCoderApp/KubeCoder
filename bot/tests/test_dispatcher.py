"""Bot acceptance criteria (slices/bot.md §AC) as in-process integration tests.

Each test drives a real :class:`~telegram.Update` through ``application.process_update``
(or a fleet-stream frame through the renderer) and asserts on the outbound Bot API payloads
captured by :class:`RecordingRequest`. The handler routing, auth gate, and conversation
state all run for real; only the network transport is stubbed.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from datetime import UTC, datetime

import pytest
from telegram import CallbackQuery, Chat, InaccessibleMessage, Update, User

from kubecoder_bot import events, fleet, handlers, render, stash, typing_indicator
from kubecoder_bot.controller_client import ControllerError
from kubecoder_bot.render import EnvList, cb, cb2
from kubecoder_bot.state import (
    CAPACITY,
    HOME,
    ClientScreen,
    ClientsView,
    CreateView,
    Dialog,
    EnvListView,
    EnvScreen,
    EnvView,
    Live,
    TimerScreen,
    TimersView,
)
from kubecoder_contracts import (
    ClientSource,
    Environment,
    EnvironmentListResponse,
    EnvironmentSessions,
    EnvStatus,
    PodInfo,
    Problem,
    RepoCleanupResult,
    SessionMode,
    SessionOpResult,
    SessionState,
    TimerFailureReason,
    TimerRunning,
    TunnelState,
    TunnelStatus,
)

from .conftest import (
    ALERT_CHAT_ID,
    CHAT_ID,
    MANUAL_URL,
    OTHER_CHAT_ID,
    SENT_MESSAGE_ID,
    FakeController,
    RecordingRequest,
    admission_error,
    client_gone_error,
    controller_down_error,
    dead_weight_issue,
    drive,
    env_issue,
    failed_setup_env,
    invalid_config_error,
    make_client,
    make_enrollment,
    make_env,
    make_one_off,
    make_session,
    make_settings,
    make_timer,
    name_conflict_error,
    ready_env,
    repo_cleanup_conflict_error,
    repo_item,
    restarted_env,
    scored,
    timer_failure,
    timer_forced_stop,
    timer_in_flight_error,
    timer_running,
    timer_success,
)

# The serialized action-bar reply keyboard the keyboard carrier installs (BT-01).
_ACTION_BAR_ROW = [{"text": "Create"}, {"text": "Envs"}, {"text": "Home"}]
# A view sent fresh into a chat with no live message known is the chat's first send: nothing goes
# out above it.
FIRST_VIEW = SENT_MESSAGE_ID
# /start sends the keyboard carrier first, which takes SENT_MESSAGE_ID, and Home below it.
START_HOME = SENT_MESSAGE_ID + 1


def _card(env_id: str, origin: EnvList = EnvList.active) -> EnvView:
    """The view of ``env_id``'s card, its « Back returning to ``origin``."""
    return EnvView(env_id, origin, EnvScreen.card)


def _card_on(d, message_id: int, env_id: str, *, chat_id: int = CHAT_ID) -> None:
    """Make ``message_id`` the chat's live message, showing ``env_id``'s card — the state a tap
    into the card leaves behind."""
    d.state.show(chat_id, message_id, _card(env_id))


def _list_on(
    d, message_id: int, which: EnvList = EnvList.active, *, chat_id: int = CHAT_ID
) -> None:
    """Make ``message_id`` the chat's live message, showing the ``which`` env list."""
    d.state.show(chat_id, message_id, EnvListView(which))


def _edits_on(d, message_id: int) -> list[dict]:
    """Every editMessageText payload aimed at ``message_id``, in order. Flows that touch several
    messages need per-message assertions rather than "the last edit"."""
    return [p for p in d.rec.of("editMessageText") if p["message_id"] == message_id]


def _bannered(banner: str, content: str) -> str:
    """The text of a view rendered under ``banner`` (spec §3.7): a quote block above it."""
    return f"<blockquote>{banner}</blockquote>\n{content}"


def _callback_data(payload: dict) -> list[str]:
    """The callback_data of every button in a specific recorded payload (``last_callback_data``
    only reaches the most recent send)."""
    buttons = RecordingRequest.buttons_of(payload)
    return [b["callback_data"] for b in buttons if "callback_data" in b]


def _gen_token(data_list: list[str]) -> str:
    """The generation token a create-picker/confirm render addressed its buttons with — read off the
    first ``r:``/``rok:``/``rbk:`` button. The create picker's token is a random per-render value
    (D146; #269), so a test reads what the render actually minted rather than reconstructing it."""
    for data in data_list:
        verb, _, rest = data.partition(":")
        if verb in (render.CB_REPO, render.CB_REPO_OK, render.CB_REPO_BACK):
            return rest.partition(":")[0]
    raise AssertionError(f"no create-picker button in {data_list}")


def _picker_token(d) -> str:
    """The generation token of the last-rendered create picker (or confirm)."""
    return _gen_token(d.rec.last_callback_data())


def _pick_indices(data_list: list[str]) -> list[str]:
    """The indices addressed by ``r:<token>:<index>`` pick buttons in a callback-data list — for
    picker-shown assertions that must not hard-code the random per-render generation token."""
    return [d.rsplit(":", 1)[1] for d in data_list if d.startswith(render.CB_REPO + ":")]


def _live_cards(d, env_id: str) -> list[int]:
    """The message ids the chat holds whose content is a live env card for ``env_id`` — identified
    by the detail keyboard's per-env Rename control, which no other view carries. More than one
    means a stale card is still on screen with working controls."""
    return [
        mid
        for mid, held in d.rec.held().items()
        if cb(render.CB_RENAME, env_id) in _callback_data(held.payload)
    ]


def _interleave_frame(d, deliver, *, when) -> list[bool]:
    """Deliver a frame — ``deliver()`` returns the awaitable — from **inside** the first Telegram
    call matching ``when(endpoint, payload)``, i.e. while that request is in flight, exactly as the
    fleet subscription's own task lets a frame interleave with a handler's ``await``. Returns a
    one-shot list that is truthy once the frame has actually been delivered, so a test can assert
    it did not silently no-op."""
    fired: list[bool] = []

    async def hook(endpoint: str, payload: dict) -> None:
        if not fired and when(endpoint, payload):
            fired.append(True)
            await deliver()

    d.rec.on_request = hook
    return fired


def _sends_when_called(d, controller, method: str) -> list[list[dict]]:
    """Arm the controller fake to snapshot the sendMessage payloads already recorded at the instant
    ``method`` is called, and return the (initially empty) list of snapshots. The controller fake's
    call log and the transport's log are separate ordered lists, so this is what makes their
    interleaving assertable — specifically that a typed-input flow sends nothing ahead of its
    controller call (spec §3.8)."""
    snapshots: list[list[dict]] = []

    def observe(call: tuple) -> None:
        if call[0] == method:
            snapshots.append(list(d.rec.of("sendMessage")))

    controller.on_call = observe
    return snapshots


# --- AC6: authorisation -----------------------------------------------------------------


def test_stray_text_with_no_live_view_sends_home_alone(controller) -> None:
    # V16 / 242 V02 — Home, as no live view is known, and nothing above it: /start alone installs
    # the action bar, so a chat's first message other than /start is answered by the view alone.
    async def body(d) -> None:
        await d.message("hello")
        [home] = d.rec.of("sendMessage")
        assert "<b>Home</b>" in home["text"]
        assert RecordingRequest.reply_keyboard(home) is None
        assert home["disable_notification"] is True
        assert d.rec.of("deleteMessage") == []
        assert list(d.rec.held()) == [FIRST_VIEW]
        assert d.live() == Live(FIRST_VIEW, HOME)

    drive(controller, body)


def test_group_message_ignored(controller) -> None:
    async def body(d) -> None:
        await d.message("/create", chat_type="group")
        assert d.rec.sends == []

    drive(controller, body)


def test_non_allowlisted_chat_ignored(controller) -> None:
    async def body(d) -> None:
        await d.message("/create", chat_id=OTHER_CHAT_ID)
        assert d.rec.sends == []

    drive(controller, body)


def test_callback_from_unauthorised_chat_ignored(controller) -> None:
    async def body(d) -> None:
        await d.tap("m:ls", chat_id=OTHER_CHAT_ID)
        assert d.rec.answers == []  # not even acked
        assert d.rec.sends == []

    drive(controller, body)


def test_action_bar_label_from_unauthorised_chat_ignored(controller) -> None:
    # The action-bar labels arrive as plain text; the group -2 input gate is content-agnostic,
    # so a label from a non-allow-listed chat must be dropped before any handler runs — no
    # controller call, no outbound send (BT-02 must not open a back door past the gate).
    async def body(d) -> None:
        await d.message("Envs", chat_id=OTHER_CHAT_ID)
        await d.message("Create", chat_id=OTHER_CHAT_ID)
        assert d.rec.sends == []
        assert controller.calls == []

    drive(controller, body)


# --- 241 §4: the input gate in an alerts chat ---------------------------------------------


async def _tap_alert(d, data: str, *, on: dict | None = None, user_id: int = CHAT_ID) -> None:
    """A tap on an alert's button in the default alerts chat, a group, by ``user_id`` — on the
    allow-list unless given — on the alert at message 90, whose content ``on`` carries."""
    await d.tap(
        data, message_id=90, chat_id=ALERT_CHAT_ID, chat_type="group", user_id=user_id, on=on
    )


def test_an_alerts_group_answers_an_allow_listed_users_alert_tap(controller) -> None:  # V29
    # The tapping user, not the chat, is what the allow-list is checked against: the group is in no
    # UI list, and the operator's own id is.
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"))
        assert controller.calls == [("cleanup_repo", "e-1")]
        assert len(d.rec.answers) == 1
        [edit] = d.rec.of("editMessageText")
        assert (edit["chat_id"], edit["message_id"]) == (ALERT_CHAT_ID, 90)
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


@pytest.mark.parametrize(
    "data",
    [cb(render.CB_CLEANUP, "e-1"), cb(render.CB_ENROLL_OK, "r-1"), cb(render.CB_ENROLL_NO, "r-1")],
)
def test_an_alert_tap_by_a_user_off_the_allow_list_is_acked_and_does_nothing(
    controller, data: str
) -> None:  # V29
    async def body(d) -> None:
        await _tap_alert(d, data, user_id=OTHER_CHAT_ID)
        assert len(d.rec.answers) == 1
        assert controller.calls == []
        assert d.rec.sends == []

    drive(controller, body)


@pytest.mark.parametrize("data", ["m:ls", cb(render.CB_ENV, "e-1"), "ren:e-1", "m:create", "junk"])
def test_any_other_tap_in_an_alerts_chat_is_acked_and_does_nothing(controller, data: str) -> None:
    # V29 — only an alert's own buttons are answered there, even by the operator.
    async def body(d) -> None:
        await _tap_alert(d, data)
        assert len(d.rec.answers) == 1
        assert controller.calls == []
        assert d.rec.sends == []

    drive(controller, body)


@pytest.mark.parametrize("text", ["/start", "/create", "Create", "Envs", "Home", "hello"])
def test_typed_input_in_an_alerts_chat_is_dropped_before_any_handler(controller, text: str) -> None:
    # V29 — from the operator in the group, and from a private chat that is only an alerts chat.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        before = list(d.rec.calls)
        await d.message(text, chat_id=ALERT_CHAT_ID, chat_type="group", user_id=CHAT_ID)
        await d.message(text, chat_id=OTHER_CHAT_ID)
        assert d.rec.calls == before  # not a single Bot API call
        assert controller.calls == []

    drive(controller, body, settings=settings)


def test_a_private_chat_only_in_the_alerts_list_answers_no_alert_tap(controller) -> None:  # V29
    # A private chat's id is its user's id, so a chat off the allow-list taps as a user off it.
    settings = make_settings(alert_chat_ids=frozenset({OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLEANUP, "e-1"), message_id=90, chat_id=OTHER_CHAT_ID)
        assert len(d.rec.answers) == 1
        assert controller.calls == []
        assert d.rec.sends == []

    drive(controller, body, settings=settings)


def test_an_alert_tap_from_a_chat_in_neither_list_is_not_even_acked(controller) -> None:  # AC6
    async def body(d) -> None:
        before = list(d.rec.calls)
        await d.tap(cb(render.CB_CLEANUP, "e-1"), chat_id=OTHER_CHAT_ID, chat_type="group")
        await d.tap(cb(render.CB_CLEANUP, "e-1"), chat_id=OTHER_CHAT_ID)
        assert d.rec.calls == before  # not even acked
        assert controller.calls == []

    drive(controller, body)


def test_a_group_in_both_lists_works_as_an_alerts_chat(controller) -> None:  # 241 P3
    # The UI gate admits private chats only, so a group on the allow-list gains no UI: its typed
    # input is dropped and its other taps do nothing, while its alert taps are still answered.
    settings = make_settings(
        allowed_chat_ids=frozenset({CHAT_ID, ALERT_CHAT_ID}),
        alert_chat_ids=frozenset({ALERT_CHAT_ID}),
    )
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        await d.message("/start", chat_id=ALERT_CHAT_ID, chat_type="group", user_id=CHAT_ID)
        await _tap_alert(d, "m:ls")
        assert controller.calls == []
        assert d.rec.sends == []
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"))
        assert controller.calls == [("cleanup_repo", "e-1")]
        assert [p["message_id"] for p in d.rec.of("editMessageText")] == [90]

    drive(controller, body, settings=settings)


def test_a_private_chat_in_both_lists_keeps_its_ui(controller) -> None:  # V10 / V31
    settings = make_settings(alert_chat_ids=frozenset({CHAT_ID}))

    async def body(d) -> None:
        await d.message("/start")
        assert d.live() == Live(START_HOME, HOME)
        await d.tap("m:ls", message_id=START_HOME)
        assert ("list_environments",) in controller.calls

    drive(controller, body, settings=settings)


def test_an_alert_tap_mid_rename_edits_the_alert_and_leaves_the_flow_waiting(controller) -> None:
    # 241 §4.3 — in a chat in both roles, an alert's button edits that alert only: it never reaches
    # the conversation, so the rename prompt still takes the typed name.
    settings = make_settings(alert_chat_ids=frozenset({CHAT_ID}))
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=70)
        await d.tap(cb(render.CB_CLEANUP, "e-1"), message_id=90)
        assert ("cleanup_repo", "e-1") in controller.calls
        assert {p["message_id"] for p in d.rec.of("editMessageText")} == {70, 90}
        await d.message("newname")
        assert ("rename_environment", "e-1", "newname") in controller.calls

    drive(controller, body, settings=settings)


# --- AC1: menu UX -----------------------------------------------------------------------


@pytest.mark.parametrize("live_known", [True, False], ids=["live-known", "none-known"])
def test_start_sends_the_carrier_and_keeps_it_above_home(controller, live_known: bool) -> None:
    # V16 / V23 / 242 V01-V03 — /start sends the welcome that installs the action bar, silent and
    # linking the manual, then Home below it, whether or not a live message is known. The welcome
    # stays: the only message deleted is the live one Home replaces.
    async def body(d) -> None:
        if live_known:
            await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.message("/start")
        carrier, home = d.rec.of("sendMessage")
        assert carrier["text"] == render.keyboard_carrier(MANUAL_URL).text
        assert f">{MANUAL_URL}</a>" in carrier["text"]
        assert carrier["disable_notification"] is True
        assert carrier["parse_mode"] == "HTML"
        assert carrier["link_preview_options"] == {"is_disabled": True}
        kb = RecordingRequest.reply_keyboard(carrier)
        assert kb["keyboard"] == [_ACTION_BAR_ROW]
        assert kb["is_persistent"] is True
        assert kb["resize_keyboard"] is True
        assert "inline_keyboard" not in carrier["reply_markup"]
        assert "<b>Home</b>" in home["text"]
        assert RecordingRequest.reply_keyboard(home) is None
        assert _deleted(d) == ([80] if live_known else [])
        assert list(d.rec.held()) == [SENT_MESSAGE_ID, START_HOME]
        assert d.rec.held()[SENT_MESSAGE_ID].reply_keyboard
        assert d.live() == Live(START_HOME, HOME)
        assert controller.calls == []

    drive(controller, body)


def test_start_asks_the_controller_for_the_manual_each_time_it_is_sent(controller) -> None:
    # Without a configured address the welcome goes by what the controller says at that moment: an
    # address that came or changed is in the next welcome, without a restart of the bot.
    settings = make_settings(manual_url=None)

    async def body(d) -> None:
        for base_url in (None, "http://192.0.2.10", "http://192.0.2.11"):
            controller.base_url = base_url
            await d.message("/start")
        welcomes = [
            p["text"] for p in d.rec.of("sendMessage") if RecordingRequest.reply_keyboard(p)
        ]
        assert welcomes == [
            render.keyboard_carrier(url).text
            for url in (None, "http://192.0.2.10/help/", "http://192.0.2.11/help/")
        ]
        assert controller.calls == [("address",)] * 3

    drive(controller, body, settings=settings)


def test_start_greets_without_the_manual_while_the_controller_does_not_answer(controller) -> None:
    # The welcome installs the action bar, so a controller that is down costs it the one sentence
    # and nothing else: Home still follows.
    controller.raise_on["address"] = ControllerError(
        503, Problem(type="controller-unreachable", title="Controller unreachable", status=503)
    )

    async def body(d) -> None:
        await d.message("/start")
        carrier, home = d.rec.of("sendMessage")
        assert carrier["text"] == render.keyboard_carrier(None).text
        assert RecordingRequest.reply_keyboard(carrier) is not None
        assert "<b>Home</b>" in home["text"]

    drive(controller, body, settings=make_settings(manual_url=None))


def test_a_repeat_start_keeps_every_carrier(controller) -> None:  # 242 V08
    # Each /start adds a carrier and leaves the earlier ones where they are: nothing tidies, tracks
    # or edits them. The Home the second /start replaces is deleted, as any live message is.
    async def body(d) -> None:
        await d.message("/start")
        await d.message("/start")
        first, _, second, _ = d.rec.of("sendMessage")
        assert RecordingRequest.reply_keyboard(first) is not None
        assert RecordingRequest.reply_keyboard(second) is not None
        assert first["text"] == second["text"] == render.keyboard_carrier(MANUAL_URL).text
        assert _deleted(d) == [START_HOME]
        assert d.rec.of("editMessageText") == []
        assert list(d.rec.held()) == [SENT_MESSAGE_ID, START_HOME + 1, START_HOME + 2]
        assert d.live() == Live(START_HOME + 2, HOME)

    drive(controller, body)


def test_after_a_bot_restart_a_fresh_send_carries_no_carrier(controller) -> None:  # 242 V02
    # A restarted bot knows no live message and still sends the view alone: the carrier /start
    # left before the restart is the chat's, and nothing re-installs, records or deletes it. Two
    # applications driven over one transport are the bot before and after the restart.
    controller.list_result = [make_env("e-1")]
    rec = RecordingRequest()

    async def before(d) -> None:
        await d.message("/start")

    async def after(d) -> None:
        assert d.live() is None
        await d.message("Envs")
        assert d.live() == Live(START_HOME + 1, EnvListView(EnvList.active))

    drive(controller, before, rec=rec)
    drive(controller, after, rec=rec)
    keyboards = [RecordingRequest.reply_keyboard(p) is not None for p in rec.of("sendMessage")]
    assert keyboards == [True, False, False]
    assert rec.of("deleteMessage") == []
    assert list(rec.held()) == [SENT_MESSAGE_ID, START_HOME, START_HOME + 1]


def test_start_mid_create_ends_the_flow_and_lands_on_home(controller) -> None:
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("Create")  # enter the workflow
        await d.message("/start")  # exit it
        assert d.live().view == HOME
        assert RecordingRequest.reply_keyboard(d.rec.of("sendMessage")[-2]) is not None
        assert d.rec.held()[d.live().message_id - 1].reply_keyboard  # the carrier, kept
        # workflow really ended: a typed name now re-sends Home, not a fuzzy search
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert d.live().view == HOME

    drive(controller, body)


_IDLE_INPUT = ["/help", "/ls", "/create", "/capacity", "/clients", "/frobnicate", "/", "hello"]


@pytest.mark.parametrize("text", _IDLE_INPUT)
def test_input_naming_no_screen_re_sends_the_live_view_below_it(controller, text: str) -> None:
    # V16 — the five dropped commands are unknown commands now; an unknown command, a bare "/" and
    # stray text all re-send the live view below them, and the message it replaces is deleted.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "ls"), message_id=80)
        controller.calls.clear()
        await d.message(text)
        [resent] = d.rec.of("sendMessage")
        assert resent["text"] == _edits_on(d, 80)[-1]["text"]
        assert _callback_data(resent) == _callback_data(_edits_on(d, 80)[-1])
        assert resent["disable_notification"] is True
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [80]
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))
        assert controller.calls == [("list_environments",)]  # re-rendered, nothing acted on

    drive(controller, body)


def test_a_non_text_message_re_sends_the_live_view_below_it(controller) -> None:  # V16
    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.photo()
        [resent] = d.rec.of("sendMessage")
        assert "<b>Home</b>" in resent["text"]
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [80]
        assert d.live() == Live(SENT_MESSAGE_ID, HOME)

    drive(controller, body)


@pytest.mark.parametrize("text", ["hello", "/start", "/frobnicate", "Envs", "Home", "Create"])
def test_an_edited_message_while_idle_is_ignored(controller, text: str) -> None:  # V16
    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        before = list(d.rec.calls)
        await d.edited(text)
        assert d.rec.calls == before
        assert controller.calls == []
        assert d.live() == Live(80, HOME)

    drive(controller, body)


# --- AC2: create by click ---------------------------------------------------------------


def test_create_shows_recent_repos_as_buttons(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]

    async def body(d) -> None:
        await d.message("Create")
        assert ("recent_repos",) in controller.calls
        assert "0" in _pick_indices(d.rec.last_callback_data())

    drive(controller, body)


def test_menu_create_button_enters_workflow(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.tap("m:create", message_id=90)  # tap Home's Create button
        assert ("recent_repos",) in controller.calls
        assert d.rec.of("editMessageText")[-1]["message_id"] == 90  # edited in place
        assert "0" in _pick_indices(d.rec.last_callback_data())
        # really in the workflow: a typed name now fuzzy-searches
        controller.matches = [scored("pvginkel/DesignAssistant", 1)]
        await d.message("desin")
        assert ("search_repos", "desin") in controller.calls

    drive(controller, body)


def test_pick_repo_creates_env_and_ready_event_updates_message(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        # tap the repo button — the callback carries the message (id 70) that held it
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)  # every create confirms (085)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        # the card heads with the env's own status word, never a create-flow word
        assert "Provisioning" in d.rec.last_text()
        assert "Creating" not in d.rec.last_text()

        env = ready_env()
        await d.state_frame(env)
        # the SAME message (id 70) is edited in place, now with links + a Tunnel button
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70
        assert "Running" in d.rec.last_text()
        assert "Ready" not in d.rec.last_text()
        assert f"{env.env_id}.home:5000" in d.rec.last_text()
        assert cb(render.CB_TUNNEL, env.env_id) in d.rec.last_callback_data()

    drive(controller, body)


# --- AC3: create by fuzzy type ----------------------------------------------------------


def test_typed_text_during_create_triggers_fuzzy_search(controller) -> None:
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")  # in the create flow, awaiting a repo
        await d.message("desinassist")
        assert ("search_repos", "desinassist") in controller.calls
        assert "0" in _pick_indices(d.rec.last_callback_data())
        assert any("DesignAssistant" in t for t in d.rec.last_button_text())

    drive(controller, body)


def test_a_search_sends_the_match_picker_below_the_query_and_deletes_the_prompt(
    controller,
) -> None:  # V26 / spec §3.8
    # The matches picker is sent below the typed query, and the picker the query answered is
    # deleted: no "Searching…" placeholder goes out, and the chat is left holding the one picker.
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")
        prompt = d.live().message_id
        sends_before = len(d.rec.of("sendMessage"))
        await d.message("desin")

        assert len(d.rec.of("sendMessage")) == sends_before + 1  # the picker, and nothing else
        picker = d.rec.of("sendMessage")[-1]
        assert picker["text"].startswith("<b>Matches</b> for “desin”")
        assert "0" in _pick_indices(_callback_data(picker))
        assert RecordingRequest.reply_keyboard(picker) is None
        assert picker["disable_notification"] is True
        assert _deleted(d) == [prompt]
        assert list(d.rec.held()) == [d.live().message_id]
        assert d.live().view == CreateView(_gen_token(_callback_data(picker)))
        assert d.rec.of("editMessageText") == []

    drive(controller, body)


def test_a_search_sends_nothing_before_the_controller_call(controller) -> None:  # V26
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")
        sends_before = list(d.rec.of("sendMessage"))
        at_call = _sends_when_called(d, controller, "search_repos")
        await d.message("desin")

        assert at_call == [sends_before]  # no placeholder ahead of the search

    drive(controller, body)


def test_a_search_refusal_re_sends_the_picker_under_the_banner_and_stays_awaiting(
    controller,
) -> None:  # V25 / V26
    # The refusal re-renders the picker the query answered below it, under a banner, its buttons
    # kept; the picker it replaces is deleted, and the flow stays in AWAITING_REPO so the next
    # typed text is a retry. No refusal is a message of its own.
    error = controller_down_error()
    controller.raise_on["search_repos"] = error

    async def body(d) -> None:
        await d.message("Create")
        prompt, view = d.live().message_id, d.live().view
        recents = d.rec.held()[prompt].payload
        await d.message("desin")

        again = d.live().message_id
        shown = d.rec.held()[again].payload
        assert again != prompt
        assert (
            shown["text"]
            == f"<blockquote>{render.refusal(error.problem)}</blockquote>\n" + (recents["text"])
        )
        assert shown["reply_markup"] == recents["reply_markup"]  # the picker's buttons stay
        assert prompt in _deleted(d)
        assert list(d.rec.held()) == [again]
        assert d.live().view == view

        controller.raise_on.pop("search_repos")
        controller.matches = [scored("pvginkel/DesignAssistant", 2)]
        await d.message("desin2")  # still awaiting a repo → a retry, not an idle re-send
        assert ("search_repos", "desin2") in controller.calls
        assert "<blockquote>" not in d.rec.held()[d.live().message_id].text  # the banner cleared

    drive(controller, body)


def test_typed_text_when_idle_does_not_search(controller) -> None:
    async def body(d) -> None:
        await d.message("random text")
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert d.live().view == HOME  # no live view known: Home

    drive(controller, body)


# --- BT-02: reply-keyboard action-bar tap routing ---------------------------------------


def _capacity_view():
    from kubecoder_contracts import CapacityView

    return CapacityView(
        node="srvk8s4",
        allocatable_memory="64Gi",
        used_memory="21Gi",
        committed_memory="8Gi",
        running_environments=0,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[],
    )


def test_action_bar_create_when_idle_enters_create(controller) -> None:  # TS-02-01
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")  # the reply-keyboard Create tap arrives as plain text
        assert ("recent_repos",) in controller.calls  # entered the create flow
        assert "0" in _pick_indices(d.rec.last_callback_data())  # repo picker shown

    drive(controller, body)


def test_action_bar_envs_when_idle_lists_envs(controller) -> None:  # TS-02-02
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Envs")
        assert ("list_environments",) in controller.calls  # the env list
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()
        assert not any(c[0] == "search_repos" for c in controller.calls)  # not fuzzy-searched

    drive(controller, body)


def test_action_bar_home_when_idle_shows_the_hub(controller) -> None:  # TS-02-03
    async def body(d) -> None:
        await d.message("Home")
        assert "Home" in d.rec.last_text()
        # the hub's five routes, in order — Timers, Capacity and Clients live here, not on the bar
        assert d.rec.last_callback_data() == [
            cb(render.CB_MENU, "create"),
            cb(render.CB_MENU, "ls"),
            cb(render.CB_MENU, "tmr"),
            cb(render.CB_MENU, "cap"),
            cb(render.CB_CLIENTS),
        ]
        assert controller.calls == []  # render-only: the hub reaches no controller
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_action_bar_envs_mid_create_abandons_and_lists(controller) -> None:  # TS-02-04
    controller.recents = [repo_item("a/b")]
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Create")  # enter the workflow
        await d.message("Envs")  # action-bar tap mid-create
        assert ("list_environments",) in controller.calls  # the hub action ran
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()
        # the create really ended: a later typed name no longer fuzzy-searches
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_action_bar_home_mid_create_abandons_and_shows_the_hub(controller) -> None:  # TS-02-05
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("Home")
        assert "Home" in d.rec.last_text()
        assert cb(render.CB_CLIENTS) in d.rec.last_callback_data()
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)  # create abandoned

    drive(controller, body)


def test_home_label_mid_rename_abandons_and_shows_the_hub(controller) -> None:  # 211 V06
    # A Home tap mid-rename behaves exactly as a Capacity tap did: the label is never captured as
    # a name, the hub renders, and the rename really ended.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.message("Home")
        assert "Home" in d.rec.last_text()
        assert not any(c == ("rename_environment", "e-1", "Home") for c in controller.calls)
        await d.message("late name")
        assert not any(c == ("rename_environment", "e-1", "late name") for c in controller.calls)

    drive(controller, body)


def test_home_capacity_button_opens_the_capacity_view(controller) -> None:  # 211 V03
    # Capacity left the action bar and survives as a hub button — the tap is the same view.
    controller.capacity_view = _capacity_view()

    async def body(d) -> None:
        await d.message("Home")
        await d.tap(cb(render.CB_MENU, "cap"), message_id=FIRST_VIEW)
        assert ("capacity",) in controller.calls
        assert "Capacity" in _edits_on(d, FIRST_VIEW)[-1]["text"]

    drive(controller, body)


def test_home_clients_button_opens_the_clients_screen(controller) -> None:  # 211 V02
    # The clients screen is reachable from the keyboard now: Home on the bar, Clients on the hub.
    controller.clients = [make_client("vscode-laptop")]

    async def body(d) -> None:
        await d.message("Home")
        await d.tap(cb(render.CB_CLIENTS), message_id=FIRST_VIEW)
        assert ("list_clients",) in controller.calls
        assert "vscode-laptop · minted" in d.rec.last_button_text()

    drive(controller, body)


def test_top_level_screens_back_out_to_the_hub(controller) -> None:  # 211 V01/V04
    # The env list, the clients list and the capacity view each carry a « Back to the hub, and the
    # tap rewrites the screen it was raised on rather than sending a new message.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    controller.capacity_view = _capacity_view()
    controller.clients = [make_client("vscode-laptop")]

    async def body(d) -> None:
        for opener in (cb(render.CB_MENU, "ls"), cb(render.CB_CLIENTS), cb(render.CB_MENU, "cap")):
            await d.tap(opener, message_id=80)
            assert cb(render.CB_MENU, "home") in d.rec.last_callback_data(), opener
            await d.tap(cb(render.CB_MENU, "home"), message_id=80)
            landed = _edits_on(d, 80)[-1]
            assert _callback_data(landed) == [
                cb(render.CB_MENU, "create"),
                cb(render.CB_MENU, "ls"),
                cb(render.CB_MENU, "tmr"),
                cb(render.CB_MENU, "cap"),
                cb(render.CB_CLIENTS),
            ], opener

    drive(controller, body)


def test_action_bar_create_mid_create_reenters(controller) -> None:  # TS-02-06
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")  # in the create flow, awaiting a repo
        first_recents = sum(1 for c in controller.calls if c == ("recent_repos",))
        assert first_recents == 1
        await d.message("Create")  # re-enter mid-create
        # recent_repos called AGAIN (re-entered) and the label is NOT a fuzzy query
        assert sum(1 for c in controller.calls if c == ("recent_repos",)) == 2
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert "0" in _pick_indices(d.rec.last_callback_data())  # picker shown again

    drive(controller, body)


def test_action_bar_label_exclusion_does_not_break_normal_mid_create_search(controller) -> None:
    # TS-02-07 — a normal repo name still fuzzy-searches mid-create (the label exclusion is exact)
    controller.recents = [repo_item("a/b")]
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desinassist")  # an ordinary name, not a label
        assert ("search_repos", "desinassist") in controller.calls

    drive(controller, body)


# --- AC4: a blocked create renders under a banner ------------------------------------------


def test_create_blocked_renders_refusal_and_creates_nothing(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.raise_on["create_environment"] = admission_error()

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)  # create is behind the confirm
        # the confirm re-renders under the refusal: the capacity numbers + a hint (R6)
        assert "5/5" in d.rec.held()[70].text
        assert "Stop or delete" in d.rec.held()[70].text
        assert cb2(render.CB_REPO_OK, tok, "0") in _callback_data(d.rec.held()[70].payload)

    drive(controller, body)


# --- slice 010 R4/R5: confirm before creating on a fuzzy match ---------------------------


def test_fuzzy_pick_confirms_and_creates_nothing_yet(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1), scored("pvginkel/Other", 3)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")  # fuzzy search → two matches
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        # the confirm names the exact repo + offers confirm/back, and creates NOTHING yet
        assert "pvginkel/DesignAssistant" in d.rec.last_text()
        assert cb2(render.CB_REPO_OK, tok, "0") in d.rec.last_callback_data()
        assert cb(render.CB_REPO_BACK, tok) in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)

    drive(controller, body)


def test_fuzzy_pick_single_match_still_confirms(controller) -> None:  # R4 (single match)
    controller.matches = [scored("pvginkel/DesignAssistant", 0)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("designassistant")  # one exact-ish match
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        # even a single match is confirmed — no auto-create, no create-on-first-tap
        assert "pvginkel/DesignAssistant" in d.rec.last_text()
        assert cb2(render.CB_REPO_OK, tok, "0") in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)

    drive(controller, body)


def test_fuzzy_confirm_yes_creates_named_repo(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        assert "Provisioning" in d.rec.last_text()
        # the create edited the same message in place
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70

    drive(controller, body)


def test_fuzzy_confirm_back_returns_to_matches_and_creates_nothing(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1), scored("pvginkel/Other", 3)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb(render.CB_REPO_BACK, tok), message_id=70)
        # back re-renders the matches list (from persisted candidates) with its title
        assert "Matches" in d.rec.last_text()
        assert "desin" in d.rec.last_text()
        # back re-renders the SAME generation, so its pick buttons carry the same token
        assert cb2(render.CB_REPO, tok, "0") in d.rec.last_callback_data()
        assert cb2(render.CB_REPO, tok, "1") in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert not any(c[0] == "search_repos" and c[1] != "desin" for c in controller.calls)

    drive(controller, body)


# --- slice 085 §4 (CT-14): every create confirms — the recents half of D076 is overruled -----


def test_recents_pick_confirms_and_creates_nothing_yet(controller) -> None:  # CT-14
    # The recents pick used to create on one tap (D076's R5 half). It now raises the same confirm a
    # fuzzy hit does, naming the exact owner/Name and creating nothing until the affirmative.
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        assert "pvginkel/DesignAssistant" in d.rec.last_text()
        assert cb2(render.CB_REPO_OK, tok, "0") in d.rec.last_callback_data()
        assert cb(render.CB_REPO_BACK, tok) in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)
        # the confirm replaced the picker in place — nothing stranded
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70

    drive(controller, body)


def test_recents_confirm_yes_creates_named_repo(controller) -> None:  # CT-14
    # The affirmative still resolves: rok: lives in AWAITING_REPO, which pick_repo stayed in.
    controller.recents = [repo_item("pvginkel/Other"), repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "1"), message_id=70)
        await d.tap(cb2(render.CB_REPO_OK, tok, "1"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        assert "Provisioning" in d.rec.last_text()
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70

    drive(controller, body)


def test_recents_confirm_back_returns_to_recents_not_an_empty_matches_title(controller) -> None:
    # CT-14, the back-nav hole: a recents pick has no search query, so backing out must re-render
    # the RECENTS picker under its own title — never `Matches for ""` — and make no controller call.
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        before = len(controller.calls)
        await d.tap(cb(render.CB_REPO_BACK, tok), message_id=70)
        assert "Recent repos" in d.rec.last_text()
        assert "Matches" not in d.rec.last_text()
        assert cb2(render.CB_REPO, tok, "0") in d.rec.last_callback_data()
        assert cb2(render.CB_REPO, tok, "1") in d.rec.last_callback_data()
        assert len(controller.calls) == before  # re-rendered from the stash, no re-fetch

    drive(controller, body)


def test_recents_back_then_pick_again_still_confirms(controller) -> None:  # CT-14
    # The candidate list survives the round trip, so the re-tapped button confirms + creates.
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb(render.CB_REPO_BACK, tok), message_id=70)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        assert cb2(render.CB_REPO_OK, tok, "0") in d.rec.last_callback_data()
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls

    drive(controller, body)


# --- #269 (D146 for the create picker): a stale confirm/pick/back after a rewrite misses ------
#
# A repo-create confirm (or picker, or back) left on screen carries its picker generation's token.
# When a later render rewrites the candidate list under a FRESH token, the stale tap misses its
# generation and degrades to a create restart — it never resolves its old index against the new list
# and creates the wrong repo. Reachable on BOTH the fuzzy-pick and recents-pick paths (slice 085
# widened confirm reachability to recents).


def test_stale_fuzzy_confirm_after_new_search_misses_and_restarts(controller) -> None:  # CT-01 #269
    # search `desin` → pick → search `tot` → tap the STALE `Yes, create`: it must NOT create the
    # wrong repo the new list holds at that index — it misses its generation and restarts.
    controller.recents = [repo_item("pvginkel/Recent")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")  # picker generation T1
        tok1 = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok1, "0"), message_id=70)  # confirm for DesignAssistant
        controller.matches = [scored("pvginkel/TotallyDifferent", 1)]
        await d.message("tot")  # a NEW search rewrites the list under a fresh token, superseding T1
        await d.tap(cb2(render.CB_REPO_OK, tok1, "0"), message_id=70)  # the stale confirm
        # the stale tap misses → NO create at all, least of all pvginkel/TotallyDifferent (#269)
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert ("recent_repos",) in controller.calls  # degraded to the create restart

    drive(controller, body)


def test_stale_recents_confirm_after_new_search_misses_and_restarts(controller) -> None:  # CT-01
    # The recents-path twin: confirm reachability was widened to recents in slice 085, so the same
    # stale-confirm hole must be closed there too.
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]

    async def body(d) -> None:
        await d.message("Create")  # recents picker generation T1
        tok1 = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok1, "0"), message_id=70)  # confirm DesignAssistant
        controller.matches = [scored("pvginkel/TotallyDifferent", 1)]
        await d.message("tot")  # a typed search rewrites the list, superseding the recents gen
        await d.tap(cb2(render.CB_REPO_OK, tok1, "0"), message_id=70)  # the stale recents confirm
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert controller.calls.count(("recent_repos",)) == 2  # restarted

    drive(controller, body)


def test_stale_repo_pick_after_new_search_misses_and_restarts(controller) -> None:  # CT-04
    # Class closure: a stale `r:` picker tap (an earlier, fresh-sent picker still on screen) also
    # misses and restarts — it does not resolve to the new generation's repo or raise its confirm.
    controller.recents = [repo_item("pvginkel/Recent")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")  # picker generation T1
        tok1 = _picker_token(d)
        controller.matches = [scored("pvginkel/TotallyDifferent", 1)]
        await d.message("tot")  # generation T2 supersedes T1
        await d.tap(cb2(render.CB_REPO, tok1, "0"), message_id=70)  # tap the STALE picker's row
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert ("recent_repos",) in controller.calls  # restarted, not a stale-repo confirm
        assert "TotallyDifferent" not in d.rec.last_text()

    drive(controller, body)


def test_stale_confirm_back_after_new_search_misses_and_restarts(controller) -> None:  # CT-04
    # Class closure: a stale `rbk:` back tap after a rewrite misses too — it restarts rather than
    # re-rendering the superseded picker generation.
    controller.recents = [repo_item("pvginkel/Recent")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")  # picker generation T1
        tok1 = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok1, "0"), message_id=70)  # confirm (its « Back is rbk:T1)
        controller.matches = [scored("pvginkel/TotallyDifferent", 1)]
        await d.message("tot")  # generation T2 supersedes T1
        await d.tap(cb(render.CB_REPO_BACK, tok1), message_id=70)  # tap the STALE confirm's « Back
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert controller.calls.count(("recent_repos",)) == 2  # restarted
        assert "DesignAssistant" not in d.rec.last_text()  # not a re-render of the T1 picker

    drive(controller, body)


def test_confirm_create_negative_index_does_not_wrap(controller) -> None:  # D146 bounds guard
    # A never-legitimately-emitted negative index on a LIVE token must not wrap to candidates[-1]
    # (Python's negative-index semantics) and create the last repo — the explicit 0 <= i < len guard
    # degrades it to a restart instead.
    controller.recents = [repo_item("pvginkel/Recent")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1), scored("pvginkel/Other", 3)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO_OK, tok, "-1"), message_id=70)
        assert not any(c[0] == "create_environment" for c in controller.calls)  # no wrap-create
        assert ("recent_repos",) in controller.calls  # degraded to restart

    drive(controller, body)


# --- AC5: env actions -------------------------------------------------------------------


def test_ls_lists_then_detail_then_stop(controller) -> None:
    env = make_env("e-1", status=EnvStatus.running)
    controller.list_result = [env]
    controller.by_id = {"e-1": env}

    async def body(d) -> None:
        await d.tap("m:ls", message_id=80)
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()

        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        assert cb(render.CB_STOP, "e-1") in d.rec.last_callback_data()

        # Stop now raises a confirm first; only the affirmative performs the stop.
        await d.tap(cb(render.CB_STOP, "e-1"), message_id=80)
        assert cb(render.CB_STOP_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert ("stop_environment", "e-1") not in controller.calls  # not yet stopped

        await d.tap(cb(render.CB_STOP_OK, "e-1"), message_id=80)
        assert ("stop_environment", "e-1") in controller.calls
        assert "Stopping" in d.rec.last_text()

    drive(controller, body)


def test_delete_asks_to_confirm_then_deletes(controller) -> None:
    # The delete confirm now GETs the env first to resolve its display label (A2) — seed by_id with
    # a named env and assert the GET precedes the confirm and the confirm body shows the label.
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}
    controller.delete_returns = make_env("e-1", name="My Env", status=EnvStatus.deleting)

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET-before-confirm to label it
        assert cb(render.CB_DELETE_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert "My Env" in d.rec.last_text()  # confirm body shows the resolved label
        assert ("delete_environment", "e-1") not in controller.calls  # not yet deleted

        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert ("delete_environment", "e-1") in controller.calls
        assert "Deleting" in d.rec.last_text()

    drive(controller, body)


@pytest.mark.parametrize("origin", list(EnvList))
def test_a_delete_of_an_env_already_gone_lands_on_the_list_its_card_came_from(
    controller, origin
) -> None:  # 241 §3.5 / V05
    # The controller answers a delete of an env it no longer holds as success, with no body: the
    # confirm backs out as a `gone` frame backs the env's screens out — onto the list its card came
    # from, fetched — and no deleted line is left behind.
    controller.delete_returns = None
    controller.list_result = [make_env("e-2", status=EnvStatus.stopped)]

    async def body(d) -> None:
        d.state.show(CHAT_ID, 80, EnvView("e-1", origin, EnvScreen.dialog))  # its delete confirm
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert ("delete_environment", "e-1") in controller.calls
        assert ("list_environments",) in controller.calls
        landed = d.rec.sends[-1]
        assert landed["message_id"] == 80  # edited in place
        assert landed["text"] == render.env_list(controller.list_result, view=origin).text
        assert "Deleted" not in landed["text"]
        assert d.live() == Live(80, EnvListView(origin))

    drive(controller, body)


def test_delete_returning_env_shows_deleting(controller) -> None:
    controller.delete_returns = make_env("e-1", status=EnvStatus.deleting)

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert "Deleting" in d.rec.last_text()

    drive(controller, body)


def test_reset_asks_to_confirm_then_resets(controller) -> None:  # BT-02 / BT-03
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.stopped)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESET, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET-before-confirm to label it
        assert cb(render.CB_RESET_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
        assert "My Env" in d.rec.last_text()  # confirm body shows the resolved label
        assert ("reset_environment", "e-1") not in controller.calls  # not yet reset

        await d.tap(cb(render.CB_RESET_OK, "e-1"), message_id=80)
        assert ("reset_environment", "e-1") in controller.calls  # confirm DOES reset
        assert "Starting" in d.rec.last_text()  # reset sets op=start → Starting…

    drive(controller, body)


def test_stop_asks_to_confirm_then_stops(controller) -> None:  # BT-01
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_STOP, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET-before-confirm to label it
        assert cb(render.CB_STOP_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
        assert "My Env" in d.rec.last_text()  # confirm body shows the resolved label
        assert ("stop_environment", "e-1") not in controller.calls  # not yet stopped

        await d.tap(cb(render.CB_STOP_OK, "e-1"), message_id=80)
        assert ("stop_environment", "e-1") in controller.calls  # confirm DOES stop
        assert "Stopping" in d.rec.last_text()

    drive(controller, body)


def test_stop_cancel_returns_to_detail_with_no_action(controller) -> None:  # BT-01
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_STOP, "e-1"), message_id=80)  # confirm shown
        assert ("stop_environment", "e-1") not in controller.calls

        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # « Back → env detail
        assert ("stop_environment", "e-1") not in controller.calls  # still no stop
        assert ("get_environment", "e-1") in controller.calls  # re-rendered the detail
        assert cb(render.CB_STOP, "e-1") in d.rec.last_callback_data()  # the running detail again

    drive(controller, body)


def test_kill_asks_to_confirm_then_kills(controller) -> None:  # BT-03
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_KILL, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET-before-confirm to label it
        assert cb(render.CB_KILL_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
        assert "My Env" in d.rec.last_text()  # confirm body shows the resolved label
        assert "force-removes the pod" in d.rec.last_text()  # the distinct force-removal copy
        assert ("kill_environment", "e-1") not in controller.calls  # not yet killed

        await d.tap(cb(render.CB_KILL_OK, "e-1"), message_id=80)
        assert ("kill_environment", "e-1") in controller.calls  # confirm DOES kill
        assert "Stopping" in d.rec.last_text()  # kill force-deletes with op=stop → Stopping…

    drive(controller, body)


def test_kill_cancel_returns_to_detail_with_no_action(controller) -> None:  # BT-03
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_KILL, "e-1"), message_id=80)  # confirm shown
        assert ("kill_environment", "e-1") not in controller.calls

        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # « Back → env detail
        assert ("kill_environment", "e-1") not in controller.calls  # still no kill
        assert ("get_environment", "e-1") in controller.calls  # re-rendered the detail
        assert cb(render.CB_KILL, "e-1") in d.rec.last_callback_data()  # the starting detail again

    drive(controller, body)


def test_a_kill_refusal_re_renders_the_confirm_under_the_banner(controller) -> None:  # V25
    # A controller refusal on Kill re-renders the view tapped — the confirm — in place, under the
    # refusal as a banner, its buttons kept so a retry works; no message of its own is sent.
    error = admission_error()
    controller.raise_on["kill_environment"] = error
    controller.by_id["e-1"] = make_env("e-1")

    async def body(d) -> None:
        await d.tap(cb(render.CB_KILL, "e-1"), message_id=80)
        confirm = d.rec.held()[80].payload
        sends_before = len(d.rec.of("sendMessage"))
        await d.tap(cb(render.CB_KILL_OK, "e-1"), message_id=80)

        assert ("kill_environment", "e-1") in controller.calls
        shown = d.rec.held()[80].payload
        assert shown["text"] == _bannered(render.refusal(error.problem), confirm["text"])
        assert "at capacity" in shown["text"]  # the admission-blocked extras ride the banner
        assert shown["reply_markup"] == confirm["reply_markup"]
        assert len(d.rec.of("sendMessage")) == sends_before
        assert d.live() == Live(
            80, EnvView("e-1", EnvList.active, EnvScreen.dialog, dialog=Dialog.kill)
        )

        del controller.raise_on["kill_environment"]
        await d.tap(cb(render.CB_KILL_OK, "e-1"), message_id=80)  # the retry, from the banner
        assert "<blockquote>" not in d.rec.held()[80].text  # the next render clears it

    drive(controller, body)


def test_callback_is_acked(controller) -> None:
    controller.list_result = []

    async def body(d) -> None:
        await d.tap("m:ls", message_id=80)
        assert d.rec.answers == [{"callback_query_id": "q-1"}]

    drive(controller, body)


# --- tunnel -----------------------------------------------------------------------------


def test_tunnel_start_re_renders_detail_in_place(controller) -> None:  # BT-02
    # A "Start tunnel" tap starts the tunnel, then GETs the env and re-renders the detail in
    # place on the tapped message (start_tunnel → get_environment → render.env_detail).
    controller.tunnel = TunnelStatus(state=TunnelState.starting)
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        # start THEN get, in order
        relevant = [c for c in controller.calls if c[0] in ("start_tunnel", "get_environment")]
        assert relevant == [("start_tunnel", "e-1"), ("get_environment", "e-1")]
        # the env detail is edited in place on the tapped message, which is live
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.live() == Live(80, _card("e-1"))
        # the detail still offers the Start-tunnel control (the tunnel isn't active yet)
        assert cb(render.CB_TUNNEL, "e-1") in d.rec.last_callback_data()
        # no one-off device-login message on a plain start (not login_required)
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_tunnel_start_active_re_render_shows_open_url_button(controller) -> None:  # BT-01/BT-02
    # When the GET'd snapshot shows an active tunnel WITH a surfaced https url, the re-rendered
    # detail offers the "Open tunnel" URL button (no callback) — no sub-screen navigation.
    url = "https://kubecoder-a3efb1.home/tunnel"
    controller.tunnel = TunnelStatus(state=TunnelState.active, url=url)
    controller.by_id = {
        "e-1": make_env("e-1", status=EnvStatus.running, tunnel_state="active", tunnel_url=url)
    }

    async def body(d) -> None:
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        assert ("start_tunnel", "e-1") in controller.calls
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # edited in place
        rows = (d.rec.sends[-1].get("reply_markup") or {}).get("inline_keyboard", [])
        open_btn = rows[0][0]
        assert open_btn["text"] == "Open tunnel"
        assert open_btn["url"] == url
        assert "callback_data" not in open_btn  # URL button — no callback to the bot

    drive(controller, body)


def test_tunnel_login_required_alerts_the_device_login(controller) -> None:  # BT-04
    controller.tunnel = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
    )
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        assert ("start_tunnel", "e-1") in controller.calls
        # the detail is re-rendered in place AND still shows Start tunnel (not active yet)
        detail_edit = d.rec.of("editMessageText")[-1]
        assert detail_edit["message_id"] == 80
        detail_rows = (detail_edit.get("reply_markup") or {}).get("inline_keyboard", [])
        detail_data = [
            b["callback_data"] for row in detail_rows for b in row if "callback_data" in b
        ]
        assert cb(render.CB_TUNNEL, "e-1") in detail_data
        # the device-login info is an alert of its own: fresh, loud, button-less, and in the
        # alerts chat alone — never in the chat the tap came from
        login = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in login] == [ALERT_CHAT_ID]
        assert "ABCD-1234" in login[-1]["text"]
        assert "github.com/login/device" in login[-1]["text"]
        assert "reply_markup" not in login[-1]  # one-off, no buttons
        assert not login[-1].get("disable_notification")

    drive(controller, body)


def test_tunnel_start_refusal_renders_inline(controller) -> None:  # BT-02 (refusal) / V25
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    error = ControllerError(409, Problem(type="conflict", title="env is not running", status=409))
    controller.raise_on["start_tunnel"] = error
    controller.by_id["e-1"] = ready_env("e-1")

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        card = d.rec.held()[80].text
        calls_before = len(controller.calls)
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        # the card re-renders under the refusal; no get_environment is reached
        assert d.rec.held()[80].text == _bannered(render.refusal(error.problem), card)
        assert controller.calls[calls_before:] == [("start_tunnel", "e-1")]

    drive(controller, body)


# --- sessions ---------------------------------------------------------------------------


def _op(name: str = "claude-2", state: SessionState = SessionState.running) -> SessionOpResult:
    return SessionOpResult(name=name, state=state, session_id="sid")


def _headless(name: str = "agent", *, title: str | None = None):
    """One headless row of a pushed set — the kind the Sessions list leaves out (#724)."""
    return make_session(name, mode=SessionMode.headless, title=title)


def test_open_sessions_lists(controller) -> None:  # TD-01 / CT-14
    # The rows carry the TITLES (distinct from the names here, so a row rendering only the name
    # would fail), each addressed <envtok>:<index> into the list this render stashed. The rows come
    # off the PUSHED set — opening the list makes no controller call at all.
    async def body(d) -> None:
        await d.sessions_frame(
            "e-1",
            [
                make_session("claude", title="Port the resume algorithm"),
                make_session(
                    "claude-2", title="Rework the Sessions UX", state=SessionState.stopped
                ),
            ],
        )
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert controller.calls == []  # rendered from the set the stream pushed, not a fetch
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # edited in place
        assert d.rec.last_button_text()[:2] == [
            "Port the resume algorithm",
            "Rework the Sessions UX",
        ]
        data = d.rec.last_callback_data()
        tok = render.envtok("e-1")
        assert cb(render.CB_SESSION_START, "e-1") in data
        assert cb2(render.CB_SESSION, tok, "0") in data  # "claude" is row 0, index-addressed
        assert cb2(render.CB_SESSION, tok, "1") in data  # "claude-2" is row 1
        assert cb(render.CB_SESSIONS, "e-1") not in data  # no Refresh — the list is push-updated
        assert cb(render.CB_ENV, "e-1") in data  # Back
        # the list render stashed (env_id, sessions) under the token scoped to THIS message, so
        # the taps resolve (D146)
        slot = stash.screen_token(80, tok)
        assert d.app.chat_data[CHAT_ID]["session_stash"][slot][0] == "e-1"

    drive(controller, body)


def test_open_session_detail_renders_from_the_stash(controller) -> None:  # TD-01b / CT-13
    # Tapping a row opens that session's detail — name, title, and Stop / « Back — with NO
    # second controller call: the session is the stashed row itself (surface ①'s per-session GET
    # returns a StatusSnapshot with no `state` — the field this screen leads with — and a session
    # started or ended since the render would shift the rows under the index), so the screen shows
    # exactly what the operator tapped.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame(
            "e-1",
            [
                make_session("claude", title="Port the resume algorithm"),
                make_session("claude-2", title="Rework the Sessions UX"),
            ],
        )
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        before = list(controller.calls)
        await d.tap(cb2(render.CB_SESSION, tok, "1"), message_id=80)  # tap row 1
        assert controller.calls == before  # render-only: no list, no GET
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # edited in place
        text = d.rec.last_text()
        assert "claude-2" in text  # the session name
        assert "Rework the Sessions UX" in text  # its title
        assert "Port the resume algorithm" not in text  # row 1, not row 0
        assert d.rec.last_button_text() == ["Stop", "« Back"]
        assert d.rec.last_callback_data() == [
            cb2(render.CB_SESSION_STOP, tok, "1"),
            cb(render.CB_SESSIONS, "e-1"),
        ]

    drive(controller, body)


def test_session_detail_lost_token_recovers_never_acts(controller) -> None:  # D146 / V25
    # A detail tap whose token has no stash (fresh chat / post-restart) can't recover the env id,
    # so it acts on nothing: the env list renders in its place under the expired banner.
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION, render.envtok("e-1"), "0"), message_id=80)
        assert controller.calls == [("list_environments",)]  # the list, and no action
        assert d.rec.held()[80].text == _bannered(
            render.view_expired(), render.env_list([make_env("e-1")]).text
        )
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # the list's own rows
        assert d.live() == Live(80, EnvListView(EnvList.active))

    drive(controller, body)


def test_session_detail_out_of_range_index_relists_that_env(controller) -> None:  # D146
    # A token HIT whose index is out of range (the list shrank) degrades WITHIN the known env: it
    # re-lists and re-renders that env's Sessions list rather than recovering non-specifically.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # stash one row for e-1
        await d.tap(cb2(render.CB_SESSION, tok, "9"), message_id=80)  # row 9 is out of range
        assert controller.calls == []  # the re-render reads the held set, never a fetch
        data = d.rec.last_callback_data()
        assert cb(render.CB_SESSION_START, "e-1") in data  # the Sessions list, not the detail
        assert cb2(render.CB_SESSION, tok, "0") in data

    drive(controller, body)


def test_start_new_no_candidates_is_direct_then_relists(controller) -> None:  # TD-02 / BT-03
    # Empty candidate set → no picker; the session starts directly cwd-less and the list re-renders
    # (today's behaviour, no empty-picker dead-end).
    controller.session_op = _op()
    controller.cwds = []

    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)
        # candidates are fetched first; the empty set starts immediately (cwd-less), then the
        # operator lands back on the list — which re-renders from the held set, with no re-fetch
        assert controller.calls == [
            ("list_session_cwds", "e-1"),
            ("start_session", "e-1", None),  # cwd-less
        ]
        # no picker was rendered — the re-rendered view is the Sessions list (Start-new present)
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()
        assert not any(
            data.startswith(render.CB_SESSION_CWD + ":") for data in d.rec.last_callback_data()
        )

    drive(controller, body)


def test_start_new_with_candidates_renders_picker(controller) -> None:  # BT-01
    # ≥1 candidate → tapping Start-new renders the launch-folder picker (no session started yet):
    # the folder rows show the candidates in discovery order with NO synthetic entry, and « Back
    # routes to the Sessions list.
    controller.cwds = ["DesignAssistant", "DesignAssistant/docs", "Other"]

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)
        # candidates fetched; nothing started yet
        assert ("list_session_cwds", "e-1") in controller.calls
        assert not any(c[0] == "start_session" for c in controller.calls)
        # the picker is edited in place
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        text = d.rec.last_text()
        assert "Launch folder" in text
        assert "Tap a folder to launch in:" in text
        # one row per candidate, addressed <envtok>:<index>, in discovery order; no synthetic entry
        data = d.rec.last_callback_data()
        tok = render.envtok("e-1")
        folder_taps = [c for c in data if c.startswith(render.CB_SESSION_CWD + ":")]
        assert folder_taps == [
            cb2(render.CB_SESSION_CWD, tok, "0"),
            cb2(render.CB_SESSION_CWD, tok, "1"),
            cb2(render.CB_SESSION_CWD, tok, "2"),
        ]
        # the verbatim /work-relative paths are the button labels (discovery order)
        labels = d.rec.last_button_text()
        assert labels[:3] == ["DesignAssistant", "DesignAssistant/docs", "Other"]
        # « Back routes to the Sessions list (env id inline); the candidates were stashed by token
        assert cb(render.CB_SESSIONS, "e-1") in data
        assert d.app.chat_data[CHAT_ID]["cwd_candidates"][stash.screen_token(80, tok)][0] == "e-1"

    drive(controller, body)


def test_pick_folder_starts_with_cwd_then_relists(controller) -> None:  # BT-02
    # A folder tap starts a session with that EXACT cwd, then the Sessions list re-renders with the
    # new session present.
    controller.cwds = ["DesignAssistant", "DesignAssistant/docs", "Other"]
    controller.session_op = _op("claude-2")

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)  # render the picker + stash
        await d.sessions_frame("e-1", [make_session("claude"), make_session("claude-2")])
        await d.tap(cb2(render.CB_SESSION_CWD, tok, "1"), message_id=80)  # pick index 1
        # started with the exact chosen cwd, then landed back on the list — with no re-fetch
        assert [c for c in controller.calls if c[0] == "start_session"] == [
            ("start_session", "e-1", "DesignAssistant/docs")
        ]
        # the final send is the Sessions list with the new session present (an untitled session's
        # title is its name, so that is what its row reads)
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.rec.last_button_text()[:2] == ["claude", "claude-2"]
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()

    drive(controller, body)


def test_pick_folder_controller_refusal_renders_inline(controller) -> None:  # slice 049 (refusal)
    # A controller refusal on the picker→tap start path takes the banner like every other
    # controller-call refusal: the picker renders with its candidate rows, then a folder tap raises
    # on start_session → the picker re-renders under the refusal and the Sessions list is NOT
    # re-rendered as a success.
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.cwds = ["DesignAssistant", "DesignAssistant/docs", "Other"]
    controller.raise_on["start_session"] = ControllerError(
        502, Problem(type="worker-unreachable", title="worker unreachable", status=502)
    )

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)  # render the picker + stash
        # the picker rendered with one row per candidate; nothing started yet
        assert "Launch folder" in d.rec.last_text()
        folder_taps = [
            c for c in d.rec.last_callback_data() if c.startswith(render.CB_SESSION_CWD + ":")
        ]
        assert folder_taps == [
            cb2(render.CB_SESSION_CWD, tok, "0"),
            cb2(render.CB_SESSION_CWD, tok, "1"),
            cb2(render.CB_SESSION_CWD, tok, "2"),
        ]
        assert not any(c[0] == "start_session" for c in controller.calls)

        await d.tap(cb2(render.CB_SESSION_CWD, tok, "1"), message_id=80)  # pick index 1
        # the start was attempted with the exact chosen cwd, then refused
        assert ("start_session", "e-1", "DesignAssistant/docs") in controller.calls
        assert "worker unreachable" in d.rec.last_text()  # the banner
        assert cb2(render.CB_SESSION_CWD, tok, "1") in d.rec.last_callback_data()  # the picker
        # the refusal short-circuits before any success re-render of the Sessions list
        assert cb(render.CB_SESSION_START, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


def test_pick_folder_lost_token_recovers_never_acts(controller) -> None:  # D146 stale recovery
    # A folder tap whose token has no stash (fresh chat / post-restart — the in-memory chat_data is
    # gone) can't recover the env id (it is out of the callback_data), so it lands on the env list
    # under the expired banner and starts NOTHING — never a re-fetch, never an action.
    controller.cwds = ["DesignAssistant", "Other"]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION_CWD, render.envtok("e-1"), "0"), message_id=80)
        # a token miss doesn't even re-fetch — it can't know which env to fetch for
        assert controller.calls == [("list_environments",)]
        assert d.rec.held()[80].text.startswith(_bannered(render.view_expired(), ""))
        assert d.live() == Live(80, EnvListView(EnvList.active))

    drive(controller, body)


def test_pick_folder_foreign_token_recovers_never_other_env(controller) -> None:  # D146 cross-env
    # A folder tap addressed with a FOREIGN token (another env's) must never resolve against the
    # stashed env's candidate list — it misses and degrades to recovery, starting nothing.
    controller.cwds = ["DesignAssistant", "Other"]

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)  # stash the picker for "e-1"
        start_before = [c for c in controller.calls if c[0] == "start_session"]
        # tap a folder addressed with env "e-2"'s token — the stash is keyed by e-1's token → miss
        await d.tap(cb2(render.CB_SESSION_CWD, render.envtok("e-2"), "0"), message_id=80)
        assert [c for c in controller.calls if c[0] == "start_session"] == start_before  # none
        assert "expired" in d.rec.last_text().lower()

    drive(controller, body)


def test_pick_folder_out_of_range_index_reopens_that_envs_picker(controller) -> None:  # D146
    # A token HIT whose index is out of range (candidates shrank) degrades WITHIN that env — it
    # re-opens the picker for the known env (re-fetch), not a non-env-specific recovery.
    controller.cwds = ["DesignAssistant", "Other"]

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)  # stash [DA, Other] for e-1
        await d.tap(cb2(render.CB_SESSION_CWD, tok, "9"), message_id=80)  # index 9 is out of range
        # the env is known from the token hit, so it re-fetches + re-renders THAT env's picker
        assert ("list_session_cwds", "e-1") in controller.calls
        assert not any(c[0] == "start_session" for c in controller.calls)
        assert "Launch folder" in d.rec.last_text()
        assert cb2(render.CB_SESSION_CWD, tok, "0") in d.rec.last_callback_data()

    drive(controller, body)


def test_stop_shows_confirm_then_calls_on_yes(controller) -> None:  # TD-03 + TD-04 + TD-05
    # The full operator path: list → the session's detail → Stop → confirm → yes. The stop removes
    # the session, so the fresh list has no detail to return to and the list is what's rendered.
    # The session name is hyphenated because the name reaches the controller from the stash, not
    # from the callback_data — every session button carries only <verb>:<envtok>:<index> (D146).
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude-2", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # render the list → stash the row
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)  # open row 0's detail
        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)  # tap Stop on the detail
        # the confirm is shown; nothing called yet
        data = d.rec.last_callback_data()
        assert cb2(render.CB_SESSION_STOP_OK, tok, "0") in data  # Yes, same envtok:index
        assert cb2(render.CB_SESSION, tok, "0") in data  # Cancel → back to the detail
        assert "claude-2" in d.rec.last_text()  # the name is resolved from the stash for display
        assert not any(c[0] == "stop_session" for c in controller.calls)

        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "0"), message_id=80)
        # the exact name is resolved off the stash and handed to the controller intact — one call,
        # with no re-listing behind it
        assert controller.calls == [("stop_session", "e-1", "claude-2")]
        # the operator lands on the Sessions list; the stopped session is still on it until the
        # env's next pushed set says otherwise — which then lands on the open screen
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()
        await d.sessions_frame("e-1", [])  # the stop reached the worker and rode back
        assert "no interactive session" in d.rec.last_text().lower()

    drive(controller, body)


def test_cancel_on_confirm_makes_no_op_call_and_returns_to_the_detail(controller) -> None:  # TD-06
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # render the list → stash
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)  # open the detail
        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)  # confirm shown
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)  # Cancel → the detail
        # the whole path is render-only, off the stash: not one controller call
        assert controller.calls == []
        assert d.rec.last_button_text() == ["Stop", "« Back"]
        assert "Port the resume algorithm" in d.rec.last_text()

    drive(controller, body)


def test_session_op_refusal_renders_inline(controller) -> None:  # TD-07 (op path) / V25
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    error = ControllerError(
        502, Problem(type="worker-unreachable", title="worker unreachable", status=502)
    )
    controller.raise_on["start_session"] = error

    async def body(d) -> None:
        await d.sessions_frame("e-1", [])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        listing = d.rec.held()[80].payload
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)
        shown = d.rec.held()[80].payload
        assert shown["text"] == _bannered(render.refusal(error.problem), listing["text"])
        assert shown["reply_markup"] == listing["reply_markup"]

    drive(controller, body)


def test_not_running_env_offers_no_sessions_entry(controller) -> None:  # TD-08
    env = make_env("e-1", status=EnvStatus.stopped)
    controller.by_id = {"e-1": env}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        data = d.rec.last_callback_data()
        ses = render.CB_SESSIONS
        assert not any(x == ses or x.startswith(ses + ":") for x in data)

    drive(controller, body)


def test_open_sessions_empty_list_renders_without_error(controller) -> None:  # TD-09
    async def body(d) -> None:
        await d.sessions_frame("e-1", [])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert controller.calls == []
        data = d.rec.last_callback_data()
        assert cb(render.CB_SESSION_START, "e-1") in data
        assert cb(render.CB_ENV, "e-1") in data
        assert "no interactive session" in d.rec.last_text().lower()

    drive(controller, body)


# --- the Sessions screen holds its message, and follows the pushed set -------------------


def test_a_pushed_set_refreshes_an_open_sessions_screen(controller) -> None:  # V06
    # With the Sessions list on screen, a session that appeared and one that was retitled reach it
    # with NO press: the frame re-renders that message in place.
    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert d.rec.last_button_text()[:1] == ["Port the resume algorithm"]
        edits_before = len(d.rec.of("editMessageText"))
        sends_before = len(d.rec.of("sendMessage"))

        await d.sessions_frame(
            "e-1",
            [
                make_session("claude", title="Ported the resume algorithm"),
                make_session("claude-2", title="Rework the Sessions UX"),
            ],
        )

        assert len(d.rec.of("sendMessage")) == sends_before  # edited, never a second message
        assert len(d.rec.of("editMessageText")) == edits_before + 1
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.rec.last_button_text()[:2] == [
            "Ported the resume algorithm",
            "Rework the Sessions UX",
        ]
        assert d.rec.last_text() == "<b>Sessions</b> (2)"

    drive(controller, body)


def test_a_pushed_set_re_stashes_the_rows_it_just_rendered(controller) -> None:  # V06 / D146
    # The row the operator taps must be the row the tap resolves: the re-render re-stashes the list
    # it put on screen, so index 0 addresses the session now at row 0 — not the one the older
    # render stashed there.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude"), make_session("claude-2")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        slot = stash.screen_token(80, tok)
        assert [s.name for s in d.app.chat_data[CHAT_ID]["session_stash"][slot][1]] == [
            "claude",
            "claude-2",
        ]

        await d.sessions_frame("e-1", [make_session("claude-2")])  # "claude" ended

        assert [s.name for s in d.app.chat_data[CHAT_ID]["session_stash"][slot][1]] == ["claude-2"]
        # and a row-0 tap on the screen the operator is looking at resolves that same session
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)
        assert "claude-2" in d.rec.last_text()
        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "0"), message_id=80)
        assert controller.calls == [("stop_session", "e-1", "claude-2")]

    drive(controller, body)


def test_a_state_frame_leaves_an_open_sessions_screen_alone(controller) -> None:  # V07
    # The Sessions list replaces the card on the live message, and a state frame repaints a live
    # card only: it leaves the list alone and sends nothing, and the card lands there again the
    # moment the screen backs out.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # the card, live on 80
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # …now showing the list
        edits_before = len(d.rec.of("editMessageText"))
        sends_before = len(d.rec.of("sendMessage"))

        await d.state_frame(ready_env("e-1"))

        assert len(d.rec.of("editMessageText")) == edits_before  # nothing edited
        assert len(d.rec.of("sendMessage")) == sends_before  # and nothing sent
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.sessions))

        # backing out restores the card, and the next frame edits it again
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        edits_before = len(d.rec.of("editMessageText"))
        await d.state_frame(ready_env("e-1"))
        assert len(d.rec.of("editMessageText")) == edits_before + 1
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert cb(render.CB_SESSIONS, "e-1") in d.rec.last_callback_data()  # the env card

    drive(controller, body)


@pytest.mark.parametrize(
    ("open_screens", "marker"),
    [
        # the session detail, its stop confirm and the launch-folder picker — each renders from
        # what the list stashed, so each is held off the card the same way
        (lambda tok: [cb2(render.CB_SESSION, tok, "0")], "Stop"),
        (
            lambda tok: [cb2(render.CB_SESSION, tok, "0"), cb2(render.CB_SESSION_STOP, tok, "0")],
            "Yes, stop",
        ),
        (lambda _tok: [cb(render.CB_SESSION_START, "e-1")], "DesignAssistant"),
    ],
)
def test_a_state_frame_leaves_the_other_session_screens_alone(
    controller, open_screens, marker
) -> None:  # V07
    controller.cwds = ["DesignAssistant"]

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude", title="Port the resume algorithm")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        for data in open_screens(tok):
            await d.tap(data, message_id=80)
        assert marker in " ".join(d.rec.last_button_text() + [d.rec.last_text()])
        edits_before = len(d.rec.of("editMessageText"))

        await d.state_frame(ready_env("e-1"))

        assert len(d.rec.of("editMessageText")) == edits_before  # the screen stands

    drive(controller, body)


def test_a_pushed_set_leaves_the_other_session_screens_alone(controller) -> None:  # V06 / D146
    # A frozen screen renders from what the list stashed — moving it under the operator, or
    # re-stashing beneath it, is the wrong-item hazard the stash exists to close. So a pushed set
    # re-renders the LIST and nothing else.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude"), make_session("claude-2")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb2(render.CB_SESSION, tok, "1"), message_id=80)  # row 1 = "claude-2"
        edits_before = len(d.rec.of("editMessageText"))

        await d.sessions_frame("e-1", [make_session("claude-2")])  # "claude" ended

        assert len(d.rec.of("editMessageText")) == edits_before  # the detail stands
        # and its Stop still resolves the session the operator opened, off the untouched stash
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "1"), message_id=80)
        assert controller.calls == [("stop_session", "e-1", "claude-2")]

    drive(controller, body)


def test_a_second_sessions_screen_does_not_re_address_the_first(controller) -> None:  # V06 / D146
    # Two of the env's session screens in one chat: an older Sessions list on a message the bot
    # could not delete (Telegram's 48-hour limit), and the detail on the newer one. The operator
    # re-opens the older list — a render of its own slot — and the row addressing of the detail
    # must not move with it, or its Stop confirms and stops a session the operator never opened.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    rec = RecordingRequest(bad_request=lambda endpoint, _: endpoint == "deleteMessage")

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("alpha"), make_session("beta")])
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=100)
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=100)  # the older list
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=200)
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=200)
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=200)  # row 0 = "alpha"
        assert "alpha" in d.rec.last_text()

        await d.sessions_frame("e-1", [make_session("beta"), make_session("alpha")])  # reordered
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=100)  # 100 re-stashes its own slot

        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=200)
        assert "alpha" in d.rec.last_text()  # the confirm names what the detail showed
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "0"), message_id=200)
        assert controller.calls[-1] == ("stop_session", "e-1", "alpha")

    drive(controller, body, rec=rec)


@pytest.mark.parametrize(
    ("verb", "dialog"),
    [
        (render.CB_STOP, Dialog.stop),
        (render.CB_KILL, Dialog.kill),
        (render.CB_DELETE, Dialog.delete),
        (render.CB_RESET, Dialog.reset),
        (render.CB_RESTART, Dialog.restart),
        (render.CB_RENAME, Dialog.rename),
    ],
)
def test_a_frame_never_repaints_a_confirm_dialog_or_the_rename_prompt(
    controller, verb, dialog
) -> None:
    # 241 §3.2 / V17: a lifecycle confirm is static; the frames its own operation produces reach
    # the card once the operator has answered it, never the dialog under their finger.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(verb, "e-1"), message_id=80)
        edits_before = len(d.rec.of("editMessageText"))

        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))

        assert len(d.rec.of("editMessageText")) == edits_before  # the dialog stands
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.dialog, dialog=dialog))

    drive(controller, body)


def test_a_gone_frame_backs_an_open_sessions_screen_out_to_the_env_list(controller) -> None:
    # 241 §3.5 / V05: the env deleted under its Sessions screen takes the operator back out of the
    # env as well — onto the list its card came from, which no longer holds it.
    controller.by_id = {"e-1": make_env("e-1", name="My Env")}

    async def body(d) -> None:
        await d.seed(make_env("e-1", name="My Env"), make_env("e-2"))
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)

        await d.gone_frame("e-1")

        landed = _edits_on(d, 80)[-1]
        assert f"{_LIST_HEADER} (1)" in landed["text"]
        assert cb(render.CB_ENV, "e-2") in _callback_data(landed)
        assert cb(render.CB_ENV, "e-1") not in _callback_data(landed)
        assert d.live() == Live(80, EnvListView(EnvList.active))
        assert d.session_sets.sessions("e-1") == []
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_stash_miss_lands_on_the_env_list_which_frames_repaint(controller) -> None:  # V25/V27
    # The expired view is no screen of its own any more: a stash miss renders the env list, which
    # the next frame repaints like any other — clearing the banner, as every next render does.
    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        # a foreign token → the env list under the expired banner
        await d.tap(cb2(render.CB_SESSION, render.envtok("e-2"), "0"), message_id=80)
        assert d.rec.held()[80].text.startswith(_bannered(render.view_expired(), ""))
        assert d.live() == Live(80, EnvListView(EnvList.active))

        await d.state_frame(ready_env("e-1"))
        assert d.rec.held()[80].text == render.env_list([ready_env("e-1")]).text

    drive(controller, body)


def test_sessions_list_shows_interactive_only_behind_a_headless_control(controller) -> None:
    # V09 / V10: the list is the interactive half, and the headless ones are one screen across
    # behind a control counting them. Both screens come off the SAME pushed set — no second call.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame(
            "e-1",
            [
                make_session("claude", title="Port the resume algorithm"),
                _headless("agent", title="Sweep the backlog"),
                _headless("agent-2", title="Lint the tree"),
            ],
        )
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert d.rec.last_button_text() == [
            "Port the resume algorithm",
            "Start new",
            "Headless (2)",
            "« Back",
        ]

        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)

        assert controller.calls == []  # both screens render off the held set, never a fetch
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # the same message
        assert d.rec.last_button_text() == ["Sweep the backlog", "Lint the tree", "« Back"]
        assert d.rec.last_callback_data() == [
            cb2(render.CB_SESSION, tok, "h0"),
            cb2(render.CB_SESSION, tok, "h1"),
            cb(render.CB_SESSIONS, "e-1"),  # backs out to the list it was opened from
        ]

    drive(controller, body)


def test_no_headless_sessions_means_no_headless_control(controller) -> None:  # V10
    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert d.rec.last_button_text() == ["claude", "Start new", "« Back"]
        assert cb(render.CB_SESSIONS_HEADLESS, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


def test_a_headless_row_offers_the_detail_and_the_stop_behind_its_confirm(controller) -> None:
    # V10: a headless row offers what an interactive row offers — nothing more (no attach: there is
    # no tmux behind it) and nothing less. The confirmed stop names the headless session and lands
    # the operator back on the screen the row came from, not on the Sessions list. Every leg past
    # the row tap is driven by tapping what the PREVIOUS screen rendered — the confirm's own two
    # controls included, the last place a ref that lost its screen could resolve into the
    # interactive list instead, where "claude-2" sits at the index "agent-2" occupies.
    controller.session_op = _op("agent-2", SessionState.stopped)

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame(
            "e-1",
            [
                make_session("claude"),
                make_session("claude-2"),
                _headless("agent"),
                _headless("agent-2"),
            ],
        )
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)
        await d.tap(cb2(render.CB_SESSION, tok, "h1"), message_id=80)  # headless row 1
        assert "agent-2" in d.rec.last_text()
        assert d.rec.last_button_text() == ["Stop", "« Back"]
        assert d.rec.last_callback_data() == [
            cb2(render.CB_SESSION_STOP, tok, "h1"),
            cb(render.CB_SESSIONS_HEADLESS, "e-1"),  # back to the Headless screen
        ]

        await d.tap(d.rec.last_callback_data()[0], message_id=80)  # Stop, as the detail rendered it
        assert "agent-2" in d.rec.last_text()  # the confirm names it
        confirm = d.rec.last_callback_data()
        assert confirm == [
            cb2(render.CB_SESSION_STOP_OK, tok, "h1"),
            cb2(render.CB_SESSION, tok, "h1"),  # cancel → back to THIS row's detail
        ]
        await d.tap(confirm[1], message_id=80)  # cancel, as the confirm rendered it
        assert "agent-2" in d.rec.last_text()  # the row's own detail, not claude-2's
        assert not any(c[0] == "stop_session" for c in controller.calls)

        await d.tap(d.rec.last_callback_data()[0], message_id=80)  # Stop again
        await d.tap(d.rec.last_callback_data()[0], message_id=80)  # Yes, stop, as rendered

        assert controller.calls == [("stop_session", "e-1", "agent-2")]
        # landed back on the Headless screen, not the Sessions list
        assert cb(render.CB_SESSIONS, "e-1") in d.rec.last_callback_data()
        assert cb(render.CB_SESSION_START, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


def test_a_headless_ref_never_resolves_into_the_interactive_list(controller) -> None:  # D146
    # The two screens mint the same message slot, so a bare index and an "h" index at the same
    # position must reach different sessions. Both rows are index 0 of their own list here.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude"), _headless("agent")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)  # re-stashes its half

        await d.tap(cb2(render.CB_SESSION, tok, "h0"), message_id=80)
        assert "agent" in d.rec.last_text() and "claude" not in d.rec.last_text()

        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)
        assert "claude" in d.rec.last_text() and "agent" not in d.rec.last_text()

    drive(controller, body)


def test_a_pushed_set_re_renders_an_open_headless_screen(controller) -> None:  # V10
    # The Headless screen follows the pushed set exactly as the list does — same mechanism, its
    # own half — and the re-render re-stashes what it rendered so the taps stay resolvable.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [_headless("agent"), _headless("agent-2")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)

        await d.sessions_frame("e-1", [_headless("agent-2")])  # "agent" ended

        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # re-rendered in place
        assert d.rec.last_button_text() == ["agent-2", "« Back"]
        # row 0 is now "agent-2": the re-render re-stashed, so the tap resolves what is on screen
        await d.tap(cb2(render.CB_SESSION, tok, "h0"), message_id=80)
        assert "agent-2" in d.rec.last_text()

    drive(controller, body)


def test_a_pushed_set_moves_the_headless_count_on_an_open_list(controller) -> None:  # V10
    # The control is part of the list, so its count is pushed like everything else on it — and it
    # disappears when the last headless session ends.
    async def body(d) -> None:
        await d.sessions_frame("e-1", [make_session("claude"), _headless("agent")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert "Headless (1)" in d.rec.last_button_text()

        await d.sessions_frame(
            "e-1", [make_session("claude"), _headless("agent"), _headless("agent-2")]
        )
        assert "Headless (2)" in d.rec.last_button_text()

        await d.sessions_frame("e-1", [make_session("claude")])  # both headless ones ended
        assert d.rec.last_button_text() == ["claude", "Start new", "« Back"]

    drive(controller, body)


def test_an_emptied_headless_screen_keeps_its_way_out(controller) -> None:
    # The control that opens the screen is gated on a non-zero count, but the set can empty under
    # the operator: the screen says so and still backs out rather than stranding them.
    async def body(d) -> None:
        await d.sessions_frame("e-1", [_headless("agent")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)

        await d.sessions_frame("e-1", [])

        assert "no headless sessions" in d.rec.last_text().lower()
        assert d.rec.last_callback_data() == [cb(render.CB_SESSIONS, "e-1")]

    drive(controller, body)


def test_a_state_frame_leaves_an_open_headless_screen_alone(controller) -> None:  # V07
    # The Headless screen is one of the env's session screens, so the env card must not replace it.
    async def body(d) -> None:
        await d.sessions_frame("e-1", [_headless("agent")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)
        edits_before = len(d.rec.of("editMessageText"))

        await d.state_frame(ready_env("e-1"))

        assert len(d.rec.of("editMessageText")) == edits_before  # the screen stands

    drive(controller, body)


def test_an_out_of_range_headless_ref_re_renders_the_headless_screen(controller) -> None:  # D146
    # The known-env degrade lands the operator back where they were — the Headless screen — rather
    # than one screen over on the Sessions list.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("claude"), _headless("agent")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS_HEADLESS, "e-1"), message_id=80)

        await d.tap(cb2(render.CB_SESSION, tok, "h9"), message_id=80)  # row 9 is out of range

        assert controller.calls == []
        assert d.rec.last_button_text() == ["agent", "« Back"]  # the Headless screen again
        assert cb(render.CB_SESSION_START, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


# --- restart ----------------------------------------------------------------------------


def test_restart_asks_to_confirm_then_restarts(controller) -> None:  # TS-02-01 / BT-01 / BT-02
    # One confirmation, then the verb — the shape every other lifecycle control already has. The
    # confirm GETs the env first to resolve its display label (A2).
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET-before-confirm to label it
        assert cb(render.CB_RESTART_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
        assert "My Env" in d.rec.last_text()  # confirm body shows the resolved label
        assert ("restart_environment", "e-1") not in controller.calls  # not yet restarted

        await d.tap(cb(render.CB_RESTART_OK, "e-1"), message_id=80)
        assert ("restart_environment", "e-1") in controller.calls  # confirm DOES restart
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # the card edits in place
        # The 202 body is the pre-recreate snapshot, so the card lands on the env's current state;
        # the `stopping`/`starting`/`ready` events are what move it (the next test).
        assert "Running" in d.rec.last_text()

    drive(controller, body)


def test_restart_cancel_returns_to_detail_with_no_action(controller) -> None:  # BT-02
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)  # confirm shown
        assert ("restart_environment", "e-1") not in controller.calls

        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # « Back → env detail
        assert ("restart_environment", "e-1") not in controller.calls  # still no restart
        assert cb(render.CB_RESTART, "e-1") in d.rec.last_callback_data()  # the running detail

    drive(controller, body)


def test_restart_lifecycle_event_lands_the_card_in_place(controller) -> None:  # TS-02-05 / BT-03
    # The restart bounces the pod, so state frames follow it. The card the confirm became is
    # the live message, so `stopping` / `starting` / `ready` edit THAT message — there is only
    # ever one card, which is what the generic lifecycle helper buys over the old two-message flow.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # the card, live on 80
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RESTART_OK, "e-1"), message_id=80)
        sends_before = len(d.rec.of("sendMessage"))

        await d.state_frame(ready_env("e-1"))

        assert len(d.rec.of("sendMessage")) == sends_before  # edited in place, no second card
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert "Running" in d.rec.last_text()
        # it landed on a running env — the running-only Restart button is back
        assert cb(render.CB_RESTART, "e-1") in d.rec.last_callback_data()
        assert d.live() == Live(80, _card("e-1"))

    drive(controller, body)


def test_restart_refusal_renders_the_composition_error_inline(controller) -> None:  # TS-02-09 / R9
    # The dev-recovery story at the bot: a faulty config is refused 422 with the full composition
    # error, and the generic refusal renderer prints its TITLE AND DETAIL in the banner. The bot
    # needs no branch of its own.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["restart_environment"] = invalid_config_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)
        confirm = d.rec.held()[80].text
        await d.tap(cb(render.CB_RESTART_OK, "e-1"), message_id=80)
        text = d.rec.held()[80].text
        banner = text.removesuffix(confirm)
        assert ".kubecoder/config.yaml is invalid" in banner
        assert "ports.0.port: input should be a valid integer" in banner
        assert d.rec.of("sendMessage") == []  # the confirm re-rendered in place, no message

    drive(controller, body)


def test_restart_not_running_409_renders_inline_refusal(controller) -> None:  # TS-02-08 / D-Q3
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    error = ControllerError(409, Problem(type="conflict", title="env is not running", status=409))
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["restart_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)
        confirm = d.rec.held()[80].text
        await d.tap(cb(render.CB_RESTART_OK, "e-1"), message_id=80)
        assert d.rec.held()[80].text == _bannered(render.refusal(error.problem), confirm)
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_rename_typed_event_during_the_prompt_delete_leaves_one_card(controller) -> None:  # CT-10
    # The same shape, narrower window: the delete of the rename prompt is itself a round-trip. A
    # frame landing inside it repaints the live message — the fresh card, never the prompt being
    # deleted — and only once the handler is done.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        assert d.live() == Live(80, _card("e-1"))
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        fired = _interleave_frame(
            d,
            # Not d.state_frame: its settle would wait on the repaint, which waits on this handler.
            lambda: d.events.handle_state(make_env("e-1", status=EnvStatus.stopped)),
            when=lambda endpoint, payload: (
                endpoint == "deleteMessage" and payload["message_id"] == 80
            ),
        )
        await d.message("My Env")
        await d.settle()
        assert fired

        held = d.rec.held()
        card_id = SENT_MESSAGE_ID  # the card, sent below the typed name
        assert _live_cards(d, "e-1") == [card_id]
        assert 80 not in held  # the prompt is deleted
        assert "Stopped" in held[card_id].text  # the frame repainted the live card
        assert d.live() == Live(card_id, _card("e-1"))

    drive(controller, body)


# --- state-frame rendering (R4/R7) ------------------------------------------------------


# The lifecycle an env goes through on its own: being created, coming up, starting, stopping,
# stopped, being deleted. None of it is worth a message in either chat — the card a chat is
# showing follows it by edit, and an env no chat is showing renders nowhere.
_QUIET_STATUSES = [
    EnvStatus.provisioning,
    EnvStatus.running,
    EnvStatus.starting,
    EnvStatus.stopping,
    EnvStatus.stopped,
    EnvStatus.deleting,
]


@pytest.mark.parametrize("status", _QUIET_STATUSES)
def test_a_lifecycle_frame_for_an_env_tracked_nowhere_sends_nothing(controller, status) -> None:
    settings = make_settings(
        allowed_chat_ids=frozenset({CHAT_ID, 7000}), alert_chat_ids=frozenset({ALERT_CHAT_ID})
    )

    async def body(d) -> None:
        await d.seed()
        await d.state_frame(make_env("e-1", status=status))  # a first sighting: an arrival
        assert d.rec.sends == []
        assert d.live() is None

    drive(controller, body, settings=settings)


@pytest.mark.parametrize(
    ("held", "arrived_at"),
    [
        (EnvStatus.stopped, EnvStatus.starting),
        (EnvStatus.starting, EnvStatus.running),
        (EnvStatus.running, EnvStatus.stopping),
        (EnvStatus.stopping, EnvStatus.stopped),
    ],
)
def test_a_lifecycle_change_to_a_tracked_card_only_edits_it(controller, held, arrived_at) -> None:
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=held))
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=arrived_at))
        assert d.rec.of("sendMessage") == []
        assert d.rec.of("editMessageText")[-1]["message_id"] == 55
        assert render._STATUS_WORD[arrived_at] in d.rec.last_text()

    drive(controller, body)


def test_an_env_arriving_at_error_alerts_every_alerts_chat(controller) -> None:  # 241 §4.1 P2
    from kubecoder_contracts import IssueSeverity

    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))
    failed = make_env(
        "e-1",
        status=EnvStatus.error,
        name="My Env",
        issues=[
            env_issue(IssueSeverity.error, "Bring-up failed", "clone failed"),
            env_issue(IssueSeverity.error, "Second error"),
        ],
    ).model_copy(update={"status_reason": "the clone of pvginkel/Shared failed"})

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.provisioning, name="My Env"))
        await d.state_frame(failed)
        sends = d.rec.of("sendMessage")
        assert {p["chat_id"] for p in sends} == {ALERT_CHAT_ID, OTHER_CHAT_ID}  # never CHAT_ID
        for p in sends:
            # the one-line shape, then the first error-severity issue line
            assert p["text"] == (
                "❌ My Env failed: the clone of pvginkel/Shared failed\n"
                "❌ <b>Error:</b> Bring-up failed — clone failed"
            )
            assert "reply_markup" not in p
            assert not p.get("disable_notification")  # LOUD
        assert d.live() is None  # an alert is never tracked

    drive(controller, body, settings=settings)


# Each chat fails in turn, so the failing chat is the first one sent to in one of the two runs,
# whatever order the frozenset iterates in.
@pytest.mark.parametrize("failing", [ALERT_CHAT_ID, OTHER_CHAT_ID])
def test_one_alerts_chat_failing_does_not_block_the_others(controller, failing) -> None:  # 241 §4
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    def reject_one(endpoint: str, payload: dict) -> bool:
        return endpoint == "sendMessage" and payload["chat_id"] == failing

    rec = RecordingRequest(bad_request=reject_one)

    async def body(d) -> None:
        await d.seed()
        await d.state_frame(make_env("e-1", status=EnvStatus.error))
        sent_to = [p["chat_id"] for p in d.rec.of("sendMessage")]
        assert sorted(sent_to) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])  # both were tried

    drive(controller, body, settings=settings, rec=rec)


def test_event_edits_tracked_message_in_place(controller) -> None:
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        assert d.rec.of("sendMessage") == []  # nothing sent — edited the live message
        assert d.rec.of("editMessageText")[-1]["message_id"] == 55
        assert "Stopped" in d.rec.last_text()
        assert cb(render.CB_START, "e-1") in d.rec.last_callback_data()  # stopped → Start/Delete

    drive(controller, body)


def test_error_event_edits_tracked_message_in_place(controller) -> None:  # BT-03
    from kubecoder_contracts import IssueSeverity

    async def body(d) -> None:
        _card_on(d, 70, "e-1")
        env = make_env(
            "e-1",
            status=EnvStatus.error,
            issues=[env_issue(IssueSeverity.error, "Bring-up failed", "clone failed")],
        )
        await d.state_frame(env)
        # the card is edited in place; the one fresh send is the failure alert, in the alerts chat
        assert [p["chat_id"] for p in d.rec.of("sendMessage")] == [ALERT_CHAT_ID]
        card = _edits_on(d, 70)[-1]["text"]
        assert "Error" in card  # the env's own status word…
        assert "Failed" not in card  # …never a pushed arrival word
        assert "clone failed" in card  # error detail surfaced
        # error → Retry/Delete buttons replace the transient keyboard, no manual Refresh
        card_data = [b["callback_data"] for b in RecordingRequest.buttons_of(_edits_on(d, 70)[-1])]
        assert cb(render.CB_START, "e-1") in card_data
        assert cb(render.CB_ENV, "e-1") not in card_data

    drive(controller, body)


def test_stopped_event_shows_status_icon_exactly_once(controller) -> None:  # BT-04
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        text = d.rec.last_text()
        pause = render._STATUS_EMOJI[EnvStatus.stopped]
        assert "Stopped" in text
        assert text.count(pause) == 1  # icon in the header only, not also in the body

    drive(controller, body)


# --- slice 101 / CT-22: the card heads with the env's own status word ---------------------

# Whatever change the bot observed, the card heads with the env's OWN status word: none of the words
# a lifecycle moment once pushed onto it (Ready, Creating…) heads it.
_DETAIL_RERENDER = [
    (EnvStatus.running, "Running", "Ready"),
    (EnvStatus.provisioning, "Provisioning", "Creating…"),
]


@pytest.mark.parametrize(("status", "word", "arrival_word"), _DETAIL_RERENDER)
def test_change_with_no_delta_heads_the_card_with_the_status_word(
    controller, status, word, arrival_word
) -> None:  # CT-22
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=status))  # the bot already holds it at this status
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=status))
        assert d.rec.of("sendMessage") == []  # a repaint edits the live card
        text = d.rec.of("editMessageText")[-1]["text"]
        assert word in text  # the env's own status word…
        assert arrival_word not in text  # …never the word its arrival announced
        assert render._STATUS_EMOJI[status] in text  # the icon comes from the status either way

    drive(controller, body)


def test_the_wire_decides_no_word(controller) -> None:  # V08/V09
    # Nothing on the wire tells the bot what to display — a state frame is the Environment and
    # nothing else. The same arrival reached from two different statuses renders the same card.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(
            make_env("e-1", status=EnvStatus.starting), make_env("e-2", status=EnvStatus.stopped)
        )
        _card_on(d, 55, "e-1")
        _card_on(d, 56, "e-2", chat_id=OTHER_CHAT_ID)
        await d.state_frame(ready_env("e-1"))
        first = d.rec.last_text()
        await d.state_frame(ready_env("e-2"))
        assert "Running" in first
        assert first.replace("e-1", "e-x") == d.rec.last_text().replace("e-2", "e-x")

    drive(controller, body, settings=settings)


def test_the_arrival_words_are_gone_from_the_vocabulary() -> None:  # 241 §3.9
    # The words a lifecycle moment pushed onto the card are gone with the push: the card heads with
    # the env's own status word, and nothing may reintroduce one.
    for module in (events, fleet, handlers):
        source = inspect.getsource(module)
        for word in ('"Creating…"', '"Ready"', '"Restarted"', '"Failed"'):
            assert word not in source


def test_resumed_is_gone_from_the_vocabulary() -> None:  # V08
    # "Collapse to one word": an env arriving at running announces as Ready however it got there,
    # so the resume-only word is gone from the bot outright — there is no desired-op marker on the
    # wire to distinguish it by, and nothing may reintroduce one.
    for module in (events, fleet, render):
        assert "Resumed" not in inspect.getsource(module)


# --- transient-state progress frames (slice 021) ----------------------------------------

# A frame carrying a transient status is the whole Environment like any other; the bot renders the
# polished in-progress word from render._STATUS_WORD plus its status icon.
_TRANSIENT_STATES = [
    (EnvStatus.stopping, "Stopping…"),
    (EnvStatus.starting, "Starting…"),
    (EnvStatus.deleting, "Deleting…"),
]


@pytest.mark.parametrize(("status", "word"), _TRANSIENT_STATES)
def test_transient_frame_edits_tracked_message_in_place(controller, status, word) -> None:  # BT-01
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=status))
        assert d.rec.of("sendMessage") == []  # nothing sent — edited the live message
        assert d.rec.of("editMessageText")[-1]["message_id"] == 55
        text = d.rec.last_text()
        assert word in text  # the polished in-progress word
        assert render._STATUS_EMOJI[status] in text  # the transient status icon

    drive(controller, body)


def test_stopping_tap_and_event_render_same_word(controller) -> None:  # BT-01 (no-flicker)
    env = make_env("e-1", status=EnvStatus.running)
    controller.list_result = [env]
    controller.by_id = {"e-1": env}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        # CB_STOP_OK (the confirm affirmative) performs the stop → stopping env from FakeController.
        await d.tap(cb(render.CB_STOP_OK, "e-1"), message_id=80)
        tap_word = render._STATUS_WORD[EnvStatus.stopping]
        assert tap_word in d.rec.last_text()

        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        # the follow-up transient event renders the IDENTICAL word — no "Stopping" → "Stopping…"
        assert tap_word in d.rec.last_text()

    drive(controller, body)


def test_starting_tap_and_event_render_same_word(controller) -> None:  # BT-01 (no-flicker)
    env = make_env("e-1", status=EnvStatus.stopped)
    controller.by_id = {"e-1": env}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_START, "e-1"), message_id=80)  # → starting env from FakeController
        tap_word = render._STATUS_WORD[EnvStatus.starting]
        assert tap_word in d.rec.last_text()

        await d.state_frame(make_env("e-1", status=EnvStatus.starting))
        assert tap_word in d.rec.last_text()  # identical word — no flicker

    drive(controller, body)


def test_deleting_tap_and_event_render_same_word(controller) -> None:  # BT-01 (no-flicker)
    controller.delete_returns = make_env("e-1", status=EnvStatus.deleting)

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)  # → deleting env returned
        tap_word = render._STATUS_WORD[EnvStatus.deleting]
        assert tap_word in d.rec.last_text()

        await d.state_frame(make_env("e-1", status=EnvStatus.deleting))
        assert tap_word in d.rec.last_text()  # identical word — no flicker

    drive(controller, body)


@pytest.mark.parametrize("origin", list(EnvList))
@pytest.mark.parametrize("screen", list(EnvScreen))
def test_a_gone_frame_backs_every_screen_of_the_env_out_to_its_list(
    controller, screen, origin
) -> None:  # 241 §3.5 / V05
    # The card, its dialogs and every session screen of a departed env back out onto the list the
    # card came from, repainted from the fleet the bot holds — the deleted line is gone.
    stopped = make_env("e-2", status=EnvStatus.stopped)

    async def body(d) -> None:
        await d.seed(make_env("e-1"), stopped)
        await d.sessions_frame("e-1", [make_session("claude")])
        d.state.show(CHAT_ID, 55, EnvView("e-1", origin, screen, ref="0", session="claude"))

        await d.gone_frame("e-1")

        expected = render.env_list([stopped], view=origin)
        landed = _edits_on(d, 55)[-1]
        assert landed["text"] == expected.text
        assert _callback_data(landed) == [b.callback_data for row in expected.buttons for b in row]
        assert d.live() == Live(55, EnvListView(origin))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_gone_frame_leaves_another_envs_screen_alone(controller) -> None:  # 241 §3.5
    async def body(d) -> None:
        await d.seed(make_env("e-1"), make_env("e-2"))
        _card_on(d, 55, "e-2")
        await d.gone_frame("e-1")
        assert d.rec.sends == []
        assert d.live() == Live(55, _card("e-2"))

    drive(controller, body)


def test_gone_frame_for_an_env_the_bot_never_held_is_silent(controller) -> None:
    async def body(d) -> None:
        await d.gone_frame("ghost")
        assert d.rec.sends == []

    drive(controller, body)


def test_agent_notification_alerts_fresh_untracked_html(controller) -> None:
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.notification_frame("e-1", "Build <b>done</b>")
        sends = d.rec.of("sendMessage")
        # one fresh alert per alerts chat, scoped to the frame's env — and none in the UI chat
        assert {p["chat_id"] for p in sends} == {ALERT_CHAT_ID, OTHER_CHAT_ID}
        for p in sends:
            assert p["parse_mode"] == "HTML"
            assert p["text"] == "<b>e-1</b>\nBuild <b>done</b>"  # verbatim, not escaped
            assert "reply_markup" not in p  # no Open: no alert navigates
        # never edits the live message and never makes the notification live
        assert d.rec.of("editMessageText") == []
        assert d.live() is None

    drive(controller, body, settings=settings)


def test_agent_notification_uses_the_held_envs_label(controller) -> None:  # TS-02-06
    # A notification frame carries the fact and nothing else, so the scoping label is the name of
    # the env the bot holds (resolved via the same fallback as a detail view); the message body
    # still passes through verbatim.
    async def body(d) -> None:
        await d.seed(make_env("e-1", name="My Env"))
        await d.notification_frame("e-1", "Build done")
        (sent,) = d.rec.of("sendMessage")
        assert sent["text"] == "<b>My Env</b>\nBuild done"  # the held name is the scoping label

    drive(controller, body)


# --- frames render in the order they arrive ----------------------------------------------


def test_frames_render_in_order_stopping_then_stopped(controller) -> None:
    # Frames arrive ordered on one subscription and are dispatched one at a time, so two changes to
    # one env render in that order: stopping then stopped, both editing the live card, the last
    # state winning. The successor to the envelope-time high-water mark the wire retired.
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        edits = d.rec.of("editMessageText")
        assert [p["message_id"] for p in edits] == [55, 55]  # both edited the live card
        assert "Stopping…" in edits[0]["text"]
        assert "Stopped" in edits[1]["text"]  # newest state wins

    drive(controller, body)


def test_a_redelivered_state_frame_renders_the_same_card(controller) -> None:
    # A state frame carries the whole environment and is idempotent, which is what retires the
    # de-duplication by envelope id rather than reimplementing it: the same frame twice leaves the
    # same card, and the second one announces nothing.
    async def body(d) -> None:
        env = make_env("e-1", status=EnvStatus.stopped)
        await d.seed(env)
        _card_on(d, 55, "e-1")
        await d.state_frame(env)
        await d.state_frame(env)
        edits = d.rec.of("editMessageText")
        assert [p["message_id"] for p in edits] == [55, 55]
        assert edits[0]["text"] == edits[1]["text"]  # the redelivery changed nothing
        assert d.rec.of("sendMessage") == []  # and announced nothing

    drive(controller, body)


def test_edit_failure_logs_and_continues(controller) -> None:  # R3 failure surface (CT-07)
    # When the live-message edit fails at the transport, the renderer logs-and-continues per
    # chat — the failure does not abort the per-env task or propagate out of handle_event.
    rec = RecordingRequest(fail_endpoints=frozenset({"editMessageText"}))

    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))  # must not raise
        assert d.rec.of("editMessageText")  # the edit was attempted

    drive(controller, body, rec=rec)


# --- slice 155 R2: the env list a chat is showing re-renders itself on events ------------

# The list message is the first view sent in each of these tests, so it carries FIRST_VIEW.
_LIST_HEADER = "<b>Environments</b>"


class _FleetController(FakeController):
    """A controller whose successive ``list_environments`` reads answer successive fleets — the
    fleet as it stood at each read — and whose read yields to the loop mid-call, the way a real
    HTTP read does. Both are what let two concurrent renders of the one list message interleave."""

    def __init__(self, fleets: list[list[Environment]], *, yields: int = 1) -> None:
        super().__init__()
        self._fleets = list(fleets)
        # How many times the read yields before answering. One is enough to interleave two renders;
        # a test that needs a coroutine spawned at the read to run as far as it *can* — up to
        # blocking on the list lock — raises it so the read is not what cuts that coroutine short.
        self._yields = yields

    async def list_environments(self, status=None, repo=None) -> EnvironmentListResponse:
        self._guard("list_environments")
        for _ in range(self._yields):
            await asyncio.sleep(0)
        fleet = self._fleets.pop(0) if len(self._fleets) > 1 else self._fleets[0]
        return EnvironmentListResponse(items=fleet)


def test_shown_env_list_re_renders_on_an_event(controller) -> None:  # V07
    # The complaint: the list is a snapshot of the moment it was asked for. It now follows the
    # fleet — no operator action, no control to tap.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Envs")
        assert "running" in " ".join(b["text"] for b in d.rec.buttons_of(d.rec.sends[-1]))
        controller.list_result = [make_env("e-1", status=EnvStatus.stopping)]
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        row_labels = d.rec.buttons_of(_edits_on(d, FIRST_VIEW)[-1])
        assert any("stopping" in b["text"] for b in row_labels)
        assert not any("Refresh" in b["text"] for b in row_labels)  # live, not tap-to-refresh (V10)

    drive(controller, body)


def test_shown_env_list_follows_fleet_membership(controller) -> None:  # V08
    # Membership follows the fleet the bot HOLDS: an env that shows up joins the list, and a
    # deleted one leaves it, without the controller being asked again.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running))
        await d.message("Envs")
        assert f"{_LIST_HEADER} (1)" in d.rec.last_text()
        await d.state_frame(ready_env("e-2"))  # created out of band
        assert f"{_LIST_HEADER} (2)" in _edits_on(d, FIRST_VIEW)[-1]["text"]
        await d.gone_frame("e-2")
        assert f"{_LIST_HEADER} (1)" in _edits_on(d, FIRST_VIEW)[-1]["text"]

    drive(controller, body)


def test_event_with_no_list_on_screen_touches_only_the_card(controller) -> None:
    # Nothing is showing the list, so the refresh touches no message but the env's own card.
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        assert [p["message_id"] for p in d.rec.of("editMessageText")] == [55]

    drive(controller, body)


def test_list_refresh_reads_the_held_fleet_not_the_controller(controller) -> None:
    # The successor to the fetch-per-event refresh: the list a chat is showing re-renders off what
    # the bot holds, so a change costs no controller call at all — and a controller that would
    # refuse one cannot leave the list stale.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running))
        await d.message("Envs")
        seen = len(d.controller.calls)
        d.controller.raise_on["list_environments"] = controller_down_error()
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        assert d.controller.calls[seen:] == []  # the refresh asked the controller nothing
        rows = d.rec.buttons_of(_edits_on(d, FIRST_VIEW)[-1])
        assert any("stopping" in b["text"] for b in rows)  # …and still followed the change

    drive(controller, body)


def test_tapping_an_env_row_stops_the_list_re_render(controller) -> None:  # V09
    env = make_env("e-1", status=EnvStatus.running)
    controller.list_result = [env]
    controller.by_id = {"e-1": env}

    async def body(d) -> None:
        await d.message("Envs")
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=FIRST_VIEW)  # into the env card
        seen = len(controller.calls)
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        assert ("list_environments",) not in controller.calls[seen:]  # no list left to refresh
        last = _edits_on(d, FIRST_VIEW)[-1]
        assert "Stopped" in last["text"]  # the card the operator moved to…
        assert _LIST_HEADER not in last["text"]  # …never rewritten back into the list

    drive(controller, body)


def test_env_card_that_becomes_the_list_is_no_longer_the_card(controller) -> None:  # V09
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        _card_on(d, 55, "e-1")  # message 55 renders the env card
        await d.tap(cb(render.CB_MENU, "ls"), message_id=55)  # « Back turns it into the list
        assert d.live() == Live(55, EnvListView(EnvList.active))
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        assert all(_LIST_HEADER in p["text"] for p in _edits_on(d, 55))  # 55 stays the list
        assert d.rec.of("sendMessage") == []  # and no card is sent for the env anywhere

    drive(controller, body)


def test_create_picker_raised_from_the_list_is_not_re_rendered_as_the_list(controller) -> None:
    # V09 — the list's own Create control rewrites that message into the repo picker.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Envs")
        await d.tap(cb(render.CB_MENU, "create"), message_id=FIRST_VIEW)
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        assert _LIST_HEADER not in _edits_on(d, FIRST_VIEW)[-1]["text"]  # still the picker

    drive(controller, body)


def test_operator_render_and_event_refresh_cannot_interleave(controller) -> None:  # V24
    # The operator's own render of the list still resolves its fleet by FETCHING, and writes the
    # same message. A change refresh landing between that fetch and its write would leave the
    # operator's older fleet on screen with nothing scheduled to correct it — the hole the shared
    # lock closes, with the operator as one of the two writers. The fetch answers the fleet as it
    # stood before the deletion, so a stale write is the one thing the assertion can see.
    fleets = [[make_env("e-a"), make_env("e-b")]]

    async def body(d) -> None:
        await d.seed(make_env("e-a"), make_env("e-b"))
        _list_on(d, 55)  # a list already on screen
        spawned: list[asyncio.Task] = []

        def spawn_event(call: tuple) -> None:
            if call[0] == "list_environments" and not spawned:
                spawned.append(asyncio.create_task(d.gone_frame("e-b")))

        d.controller.on_call = spawn_event
        await d.tap(cb(render.CB_MENU, "ls"), message_id=55)  # « Back re-renders the list in place
        await asyncio.gather(*spawned)
        assert f"{_LIST_HEADER} (1)" in _edits_on(d, 55)[-1]["text"]

    drive(_FleetController(fleets), body)


def test_event_during_the_render_that_claims_the_list_still_refreshes_it(controller) -> None:  # V24
    # The render that MAKES the list live is the same hazard, and it is the reachable half: every
    # route into the list starts from another view — the action bar fresh-sends, and
    # « Back arrives on the env card. An event landing while that render is in flight must still
    # repaint the list the render is about to become; dropping it leaves the operator's older
    # fleet on screen with nothing scheduled to correct it.
    fleets = [[make_env("e-1", status=EnvStatus.running)]]  # the render's own read

    async def body(d) -> None:
        spawned: list[asyncio.Task] = []

        def spawn_event(call: tuple) -> None:
            if call[0] == "list_environments" and not spawned:
                spawned.append(
                    asyncio.create_task(d.state_frame(make_env("e-1", status=EnvStatus.stopping)))
                )

        d.controller.on_call = spawn_event
        await d.tap(cb(render.CB_MENU, "ls"), message_id=55)  # « Back, on an unclaimed message
        await asyncio.gather(*spawned)
        rows = d.rec.buttons_of(_edits_on(d, 55)[-1])
        assert any("stopping" in b["text"] for b in rows)

    drive(_FleetController(fleets, yields=10), body)


# --- slice 190 R4: a reconnect's reseed reaches the screen -------------------------------

# Every test here reseeds through the production entry point (``Driver.seed`` → ``events.seed``),
# which is what the subscription runs on EVERY connect — so the second call in a test is a
# reconnect, and the changes it adopts are exactly the ones whose frames no subscriber was there
# to read.


def test_a_reconnect_seed_re_renders_the_list_a_chat_is_showing(controller) -> None:  # V11
    # The complaint: the seed replaced the held fleet correctly and rendered none of it, so the
    # list kept its old count, its departed row and its stale status until an unrelated env
    # produced a frame — on a quiet fleet, indefinitely.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running), make_env("e-2"))
        await d.message("Envs")
        assert f"{_LIST_HEADER} (2)" in d.rec.last_text()

        # the stream drops; e-2 is deleted and e-1 errors while the bot is away
        await d.seed(make_env("e-1", status=EnvStatus.error))

        last = _edits_on(d, FIRST_VIEW)[-1]  # no Envs press, no frame for an unrelated env
        assert f"{_LIST_HEADER} (1)" in last["text"]
        rows = d.rec.buttons_of(last)
        assert any("error" in b["text"] for b in rows)
        assert cb(render.CB_ENV, "e-2") not in [b["callback_data"] for b in rows]

    drive(controller, body)


def test_a_reconnect_seed_backs_out_of_an_env_that_vanished_while_disconnected(controller) -> None:
    # V12: the departure the env is owed is the one the stream renders — its screen backs out onto
    # the list its card came from, and its session set is dropped.
    controller.by_id = {"e-2": make_env("e-2", name="Gone Env")}

    async def body(d) -> None:
        await d.seed(make_env("e-1"), make_env("e-2", name="Gone Env"))
        await d.sessions_frame("e-2", [make_session("claude")])
        await d.tap(cb(render.CB_ENV, "e-2"), message_id=80)  # e-2's card
        await d.tap(cb(render.CB_SESSIONS, "e-2"), message_id=80)  # …now its Sessions screen

        await d.seed(make_env("e-1"))

        landed = _edits_on(d, 80)[-1]
        assert f"{_LIST_HEADER} (1)" in landed["text"]
        assert cb(render.CB_ENV, "e-2") not in _callback_data(landed)
        assert d.live() == Live(80, EnvListView(EnvList.active))
        assert d.session_sets.sessions("e-2") == []
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_reconnect_seed_re_renders_a_tracked_card_and_announces_nothing(controller) -> None:
    # V13. The env moved while the bot was away: it came back up, restarted involuntarily and has
    # a repo cleanup pending — every trigger the observed path fires on. The seed observes
    # nothing, so the card takes the word it synthesizes from the status and neither standalone
    # message goes out.
    moved = restarted_env("e-1").model_copy(update={"cleanup_pending": True})

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.stopped))
        _card_on(d, 55, "e-1")

        await d.seed(moved)

        card = _edits_on(d, 55)[-1]["text"]
        assert "Running" in card  # the synthesized status word…
        assert "Ready" not in card  # …never the word an observed arrival would have earned
        assert "Restarted" not in card
        # nothing broadcast: no cleanup notice, no restart message
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_reconnect_seed_leaves_a_session_screen_on_screen(controller) -> None:  # V13
    # The card re-render goes through the same hold-off every frame does: the message showing a
    # session screen is the view the operator is on, and replacing it under them is the hazard.
    controller.by_id = {"e-1": make_env("e-1")}

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        seen = len(_edits_on(d, 80))
        broadcasts = list(d.rec.of("sendMessage"))

        await d.seed(make_env("e-1", status=EnvStatus.stopped))

        assert len(_edits_on(d, 80)) == seen  # the screen stands, and the card did not land there
        assert d.rec.of("sendMessage") == broadcasts  # nor anything sent instead

    drive(controller, body)


def test_the_first_connect_of_the_process_renders_nothing(controller) -> None:  # V14
    # At lifespan start no chat has a live message, so the seed that adopts the whole fleet must
    # stay exactly as quiet as it always was — never sending the fleet into any chat.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(ready_env("e-1"), make_env("e-2", status=EnvStatus.error))
        assert d.rec.sends == []  # neither an edit nor a send, in either allow-listed chat

    drive(controller, body, settings=settings)


def test_a_quiet_reconnect_re_renders_anyway(controller) -> None:  # V14
    # No diffing seed: a reconnect that adopts an UNCHANGED fleet re-issues the identical card and
    # list edits, which Telegram answers "message is not modified" and ``send_or_edit`` swallows.
    # That swallow is what pays for the unconditional re-render, and it is why nothing here has to
    # compare the adopted fleet against the held one.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        _card_on(d, 55, "e-1")
        _list_on(d, 56, chat_id=OTHER_CHAT_ID)

        await d.seed(make_env("e-1"))

        edits = d.rec.of("editMessageText")
        assert sorted((p["chat_id"], p["message_id"]) for p in edits) == sorted(
            [(CHAT_ID, 55), (OTHER_CHAT_ID, 56)]
        )

    drive(controller, body, settings=settings)


# --- slice 194 R1: a read fault is a degradation, not a departure -----------------------


def test_a_reconnect_seed_holds_an_env_the_controller_could_not_project(controller) -> None:
    # #778: the fetch is not proof of absence. An env whose metadata read faulted is absent from
    # ``items`` while still being there, and the diff used to hand it to ``handle_gone`` — a
    # terminal departure from a live env's screens that nothing corrects. It is now subtracted, so
    # its screen, its set and its row stand exactly as they were, while the env genuinely deleted
    # in the same fetch still takes its departure. One chat per view, each with its live message.
    third_chat = 7000
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID, third_chat}))
    controller.by_id = {"e-2": make_env("e-2", name="Degraded Env")}

    async def body(d) -> None:
        await d.seed(make_env("e-1"), make_env("e-2", name="Degraded Env"), make_env("e-3"))
        await d.sessions_frame("e-2", [make_session("claude")])
        await d.tap(cb(render.CB_ENV, "e-2"), message_id=80)  # e-2's card
        await d.tap(cb(render.CB_SESSIONS, "e-2"), message_id=80)  # …now its Sessions screen
        _card_on(d, 81, "e-3", chat_id=OTHER_CHAT_ID)
        await d.message("Envs", chat_id=third_chat)  # the first view sent, so FIRST_VIEW
        seen = len(_edits_on(d, 80))
        broadcasts = list(d.rec.of("sendMessage"))

        await d.seed(make_env("e-1"), unprojectable=["e-2"])

        assert len(_edits_on(d, 80)) == seen  # nothing was rendered onto e-2 at all…
        # …and it kept its screen and its set
        assert d.live() == Live(80, EnvView("e-2", EnvList.active, EnvScreen.sessions))
        assert d.session_sets.sessions("e-2") != []
        assert d.rec.of("sendMessage") == broadcasts  # the seed stayed silent
        rows = d.rec.buttons_of(_edits_on(d, FIRST_VIEW)[-1])
        assert cb(render.CB_ENV, "e-2") in [b["callback_data"] for b in rows]  # its row stands
        # and the departure diff still departs what genuinely went (gone frames never replay)
        assert d.live(OTHER_CHAT_ID) == Live(81, EnvListView(EnvList.active))
        assert cb(render.CB_ENV, "e-3") not in [b["callback_data"] for b in rows]

    drive(controller, body, settings=settings)


def test_a_reconnect_seed_skips_a_degraded_env_it_was_not_holding(controller) -> None:
    # The fetch carries no state for an unprojectable env, so there is nothing to adopt: an env the
    # bot was not already holding is skipped, not conjured into the list from its id alone.
    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        _list_on(d, 56)

        await d.seed(make_env("e-1"), unprojectable=["e-9"])

        last = _edits_on(d, 56)[-1]
        assert f"{_LIST_HEADER} (1)" in last["text"]
        assert cb(render.CB_ENV, "e-9") not in [b["callback_data"] for b in d.rec.buttons_of(last)]
        assert d.rec.of("sendMessage") == []  # and the seed observes nothing, as ever

    drive(controller, body)


# --- slice 199 R2: the env list names what the fetch withheld ----------------------------


def test_the_env_list_names_an_environment_it_could_not_project(controller) -> None:  # V03
    # #807: the fetch answers a fleet one short, and the render read ``items`` alone — the withheld
    # env left the screen with no word at all. It is named in one line after the list instead.
    async def body(d) -> None:
        controller.list_result = [make_env("e-1")]
        controller.unprojectable = ["e-2"]

        await d.message("Envs")

        sent = d.rec.sends[-1]
        assert f"{_LIST_HEADER} (1)" in sent["text"]
        assert "<code>e-2</code>" in sent["text"]
        assert cb(render.CB_ENV, "e-2") not in [b["callback_data"] for b in d.rec.buttons_of(sent)]
        # The stream-driven refresh renders the fleet the bot HOLDS, which retains a withheld env's
        # last projection: it has nothing withheld to name and carries no line.
        await d.state_frame(make_env("e-1"))
        assert "e-2" not in _edits_on(d, FIRST_VIEW)[-1]["text"]

    drive(controller, body)


# --- R2: malformed agent.notification arrives degraded, not lost ------------------------


def test_agent_notification_bad_request_degrades_to_escaped(controller) -> None:  # R2
    # The verbatim send raises a BadRequest (malformed markup); the bot re-sends the message
    # HTML-escaped as plain text so the ping still arrives.
    def reject_broken(endpoint: str, payload: dict) -> bool:
        return endpoint == "sendMessage" and "<broken>" in payload.get("text", "")

    rec = RecordingRequest(bad_request=reject_broken)

    async def body(d) -> None:
        await d.notification_frame("e-1", "build <broken> markup")
        sends = d.rec.of("sendMessage")
        assert len(sends) == 2  # the rejected verbatim attempt, then the degraded fallback
        assert "<broken>" in sends[0]["text"]  # first attempt kept the agent markup verbatim
        # the fallback neutralised the broken markup, keeps the label, and carries no control
        fallback = sends[1]
        assert fallback["chat_id"] == ALERT_CHAT_ID
        assert "&lt;broken&gt;" in fallback["text"]
        assert "<broken>" not in fallback["text"]
        assert "<b>e-1</b>" in fallback["text"]  # scoping header preserved
        assert "reply_markup" not in fallback  # no Open: no alert navigates

    drive(controller, body, rec=rec)


def test_the_degrade_is_per_alerts_chat(controller) -> None:  # R2
    # One alerts chat's Telegram rejects the verbatim markup; the other took it. Only the chat that
    # rejected it is sent the degraded copy.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    def reject_in_one(endpoint: str, payload: dict) -> bool:
        return (
            endpoint == "sendMessage"
            and payload["chat_id"] == OTHER_CHAT_ID
            and "<b>done</b>" in payload["text"]
        )

    rec = RecordingRequest(bad_request=reject_in_one)

    async def body(d) -> None:
        await d.notification_frame("e-1", "Build <b>done</b>")
        texts = {}
        for p in d.rec.of("sendMessage"):
            texts.setdefault(p["chat_id"], []).append(p["text"])
        assert texts[ALERT_CHAT_ID] == ["<b>e-1</b>\nBuild <b>done</b>"]
        assert texts[OTHER_CHAT_ID] == [
            "<b>e-1</b>\nBuild <b>done</b>",
            "<b>e-1</b>\nBuild &lt;b&gt;done&lt;/b&gt;",
        ]

    drive(controller, body, settings=settings, rec=rec)


def test_well_formed_notification_not_degraded(controller) -> None:  # R2 (no false degrade)
    # A well-formed notification takes the verbatim path once and is never escaped, even with the
    # degrade machinery armed (the predicate only fires on the broken marker).
    def reject_broken(endpoint: str, payload: dict) -> bool:
        return endpoint == "sendMessage" and "<broken>" in payload.get("text", "")

    rec = RecordingRequest(bad_request=reject_broken)

    async def body(d) -> None:
        await d.notification_frame("e-1", "Build <b>done</b>")
        sends = d.rec.of("sendMessage")
        assert len(sends) == 1  # verbatim only — no fallback
        assert "Build <b>done</b>" in sends[0]["text"]  # markup passed through, unescaped
        assert "&lt;b&gt;" not in sends[0]["text"]

    drive(controller, body, rec=rec)


# --- BT-07/BT-08: silent/loud fresh-send hygiene ----------------------------------------

# Every alert is loud; a lifecycle change sends nothing to be loud or silent about
# (test_a_lifecycle_frame_for_an_env_tracked_nowhere_sends_nothing).


def test_env_failed_alert_is_loud(controller) -> None:  # TS-05-02
    from kubecoder_contracts import IssueSeverity

    async def body(d) -> None:
        env = make_env(
            "e-1",
            status=EnvStatus.error,
            issues=[env_issue(IssueSeverity.error, "Bring-up failed", "clone failed")],
        )
        await d.state_frame(env)
        sends = d.rec.of("sendMessage")
        assert sends  # it alerted
        for p in sends:
            # LOUD: falsy-or-absent (PTB omits the key when unset, emits False when passed False)
            assert not p.get("disable_notification")

    drive(controller, body)


def test_agent_notification_alert_is_loud(controller) -> None:  # TS-05-03
    async def body(d) -> None:
        await d.notification_frame("e-1", "Build done")
        sends = d.rec.of("sendMessage")
        assert sends
        for p in sends:
            assert not p.get("disable_notification")  # LOUD: falsy-or-absent

    drive(controller, body)


def test_restart_alert_is_loud(controller) -> None:  # #349 (R3) — loud by ruling
    # The restart alert pages: it exists so the operator learns of the restart when it happens,
    # which a silent send (or the card's in-place edit) would not do.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running))
        await d.state_frame(restarted_env("e-1"))
        (alert,) = d.rec.of("sendMessage")
        assert alert["text"] == "🔁 e-1 restarted: OOMKilled (exit 137)"
        assert not alert.get("disable_notification")  # LOUD: falsy-or-absent

    drive(controller, body)


def test_lifecycle_edit_path_stays_silent_no_flag(controller) -> None:  # TS-05-04
    async def body(d) -> None:
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        # edited in place (nothing sent); the edit path never carries disable_notification
        edits = d.rec.of("editMessageText")
        assert edits and edits[-1]["message_id"] == 55
        for p in edits:
            assert "disable_notification" not in p
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_refusal_is_no_message_of_its_own(controller) -> None:  # V25 / spec §3.4, §3.7
    # A refused tap re-renders the tapped view in place; a refused send re-sends the live view
    # below it, silent like every fresh send in a UI chat. Neither is a loud message of its own.
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.raise_on["create_environment"] = admission_error()
    controller.raise_on["search_repos"] = admission_error()

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        sends_before = len(d.rec.of("sendMessage"))
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)  # create is behind the confirm
        assert len(d.rec.of("sendMessage")) == sends_before
        assert "5/5" in d.rec.held()[70].text  # the refusal, bannered onto the confirm
        assert d.live().view == CreateView(tok, "0")  # still the confirm: a retry works

        await d.message("desin")
        refused = d.rec.of("sendMessage")[-1]
        assert "5/5" in refused["text"]
        assert refused["disable_notification"] is True

    drive(controller, body)


def test_send_or_edit_reply_markup_selection(controller) -> None:  # TS-05-06
    # (a) the keyboard carrier carries a ReplyKeyboardMarkup and NO inline keyboard, the view sent
    # below it the reverse; (b) an inline-keyboard fresh send (the enrollment alert) is an
    # InlineKeyboardMarkup, not a reply keyboard; (c) the edit path never carries a reply keyboard.
    async def body(d) -> None:
        # (a) the carrier, and Home below it
        await d.message("/start")
        carrier, home = d.rec.of("sendMessage")
        markup = carrier.get("reply_markup") or {}
        assert "keyboard" in markup  # a ReplyKeyboardMarkup
        assert "inline_keyboard" not in markup  # never both at once
        home_markup = home.get("reply_markup") or {}
        assert "inline_keyboard" in home_markup
        assert "keyboard" not in home_markup

        # (b) inline-keyboard fresh send: an alert carrying its buttons
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        bcast = d.rec.of("sendMessage")[-1]
        bcast_markup = bcast.get("reply_markup") or {}
        assert "inline_keyboard" in bcast_markup  # an InlineKeyboardMarkup
        assert "keyboard" not in bcast_markup  # NOT a reply keyboard

        # (c) the edit path: a repaint of the live card never carries a reply keyboard
        _card_on(d, 55, "e-3")
        await d.state_frame(make_env("e-3", status=EnvStatus.stopped))
        edit = d.rec.of("editMessageText")[-1]
        edit_markup = edit.get("reply_markup") or {}
        assert "keyboard" not in edit_markup  # never a reply keyboard on editMessageText

    drive(controller, body)


# --- BT-09..BT-11: Headlamp link carried on the snapshot, through both surfaces ----------
#
# The link rides `Environment.logs_url`, which the controller derives and surfaces (D171), so these
# drive it off the fixture snapshot — there is no bot-side setting to configure. That the SAME
# value reaches both surfaces is the point: the controller sets it at one projection seam, so a
# surface-① read and a state frame carry it identically.

_LOGS_URL = "https://kubecoder.home/logs/e-1"


def test_headlamp_link_rendered_from_snapshot_through_show_env_handler(controller) -> None:  # TS-07
    controller.by_id = {"e-1": failed_setup_env("e-1", logs_url=_LOGS_URL)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # open the detail from the list
        edit = d.rec.of("editMessageText")[-1]
        assert f'<a href="{_LOGS_URL}">Open in Headlamp</a>' in edit["text"]

    drive(controller, body)


def test_headlamp_link_rendered_from_snapshot_through_events(controller) -> None:  # TS-07-02
    async def body(d) -> None:
        _card_on(d, 70, "e-1")
        await d.state_frame(failed_setup_env("e-1", status=EnvStatus.error, logs_url=_LOGS_URL))
        edit = d.rec.of("editMessageText")[-1]
        assert f'<a href="{_LOGS_URL}">Open in Headlamp</a>' in edit["text"]

    drive(controller, body)


def test_headlamp_link_absent_when_snapshot_carries_no_logs_url(controller) -> None:  # TS-07
    # The controller leaves logs_url null when it has no headlampLogsUrl configured; the bot then
    # renders no link, with no error — the pre-chart-tail state.
    controller.by_id = {"e-1": failed_setup_env("e-1")}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        assert "Headlamp" not in d.rec.of("editMessageText")[-1]["text"]

    drive(controller, body)


# --- slice 052: rename capture + set / clear / name-conflict (BT-01/02/03/09) ------------


def test_rename_capture_then_set(controller) -> None:  # TS-05-01
    # Tap Rename → the prompt appears (Clear + « Back), edited onto the detail message; then a typed
    # name calls rename_environment and the detail re-renders with the new title.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        assert ("get_environment", "e-1") in controller.calls  # GET to label the prompt
        prompt = d.rec.of("editMessageText")[-1]
        assert prompt["message_id"] == 80  # prompt edited in place
        data = [
            b["callback_data"]
            for row in (prompt.get("reply_markup") or {}).get("inline_keyboard", [])
            for b in row
            if "callback_data" in b
        ]
        assert cb(render.CB_RENAME_CLEAR, "e-1") in data  # Clear control
        assert cb(render.CB_ENV, "e-1") in data  # « Back

        await d.message("My Env")  # the typed new name
        assert ("rename_environment", "e-1", "My Env") in controller.calls
        # The typed path sends the new card below the name; the prompt at 80 is then deleted, so
        # its own render is the flow's only edit.
        assert "<b>My Env</b>" in d.rec.of("sendMessage")[-1]["text"]
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80

    drive(controller, body)


def test_rename_keeps_the_env_status_the_card_already_showed(controller) -> None:
    # The real rename re-projects the env through `derive_status` and never moves the status, so a
    # provisioning env's card still heads Provisioning once the new name lands.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.provisioning)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("My Env")
        text = d.rec.of("sendMessage")[-1]["text"]
        assert "<b>My Env</b>" in text
        assert "Provisioning" in text
        assert "Running" not in text

    drive(controller, body)


def test_rename_clear_resets_to_env_id(controller) -> None:  # TS-05-02
    # Tap Rename on a named env → tap the Clear control → rename with an empty name → the detail
    # shows the env_id as the title (no secondary line).
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-1"), message_id=80)
        assert ("rename_environment", "e-1", "") in controller.calls  # cleared (empty name)
        text = d.rec.of("editMessageText")[-1]["text"]  # the in-place detail edit (a tap flow)
        lines = text.splitlines()
        assert "<b>e-1</b>" in lines  # title falls back to env_id
        assert "e-1" not in lines  # no duplicate bare secondary identifier line

    drive(controller, body)


def test_rename_back_cancels_with_no_call(controller) -> None:  # TS-05-03
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # prompt shown
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # « Back / cancel
        assert not any(c[0] == "rename_environment" for c in controller.calls)  # no rename
        # the detail re-rendered in place; a later typed text is NOT captured as a name
        assert "<b>My Env</b>" in d.rec.last_text()
        await d.message("late text")
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        assert "<b>My Env</b>" in d.rec.last_text()  # the card re-sent, not a rename
        assert d.live().view == _card("e-1")

    drive(controller, body)


def test_rename_capture_without_active_state_is_no_op(controller) -> None:  # TS-05-04
    # A typed-name text with no rename in progress (lost stash / never entered) never calls rename;
    # it falls through to the idle re-send — Home, with no live view known.
    async def body(d) -> None:
        await d.message("My Env")
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        assert d.live().view == HOME

    drive(controller, body)


def test_rename_name_conflict_stays_awaiting_then_retry_succeeds(controller) -> None:  # TS-06
    # V26 — a 409 name-conflict re-sends the prompt below the typed name under the refusal (bot
    # line + problem detail), deletes the prompt it replaces, and stays AWAITING_NAME — a second
    # name retries (no re-tap of Rename) and succeeds.
    error = name_conflict_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        prompt = d.rec.held()[80].payload
        await d.message("Taken")  # first attempt → name-conflict
        assert ("rename_environment", "e-1", "Taken") in controller.calls
        assert len(d.rec.of("sendMessage")) == 1  # the prompt again, and nothing else
        again = d.rec.held()[SENT_MESSAGE_ID].payload
        assert again["text"] == _bannered(render.refusal(error.problem), prompt["text"])
        assert "already used by another environment" in again["text"]  # bot-authored line
        assert "another environment already uses that name" in again["text"]  # problem detail
        assert again["reply_markup"] == prompt["reply_markup"]  # Clear and « Back stay
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]  # the first prompt is deleted
        rename = EnvView("e-1", EnvList.active, EnvScreen.dialog, dialog=Dialog.rename)
        assert d.live() == Live(SENT_MESSAGE_ID, rename)

        # still awaiting — a second name retries without re-tapping Rename
        controller.raise_on.pop("rename_environment")
        await d.message("Fresh Name")
        assert ("rename_environment", "e-1", "Fresh Name") in controller.calls
        card = d.rec.of("sendMessage")[-1]
        assert "<b>Fresh Name</b>" in card["text"]
        assert "<blockquote>" not in card["text"]
        assert list(d.rec.held()) == [SENT_MESSAGE_ID + 1]  # the re-sent prompt is deleted too
        assert d.live() == Live(SENT_MESSAGE_ID + 1, _card("e-1"))

    drive(controller, body)


def test_rename_other_refusal_renders_and_ends(controller) -> None:  # TS-06-03
    # A non-name-conflict refusal (e.g. 422) takes the banner and ENDS the conversation (not a
    # retry loop) — a later typed text is no longer captured as a name.
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = ControllerError(
        422, Problem(type="validation-error", title="name too long", status=422)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("x" * 200)
        assert "name too long" in d.rec.of("sendMessage")[-1]["text"]
        # the conversation ended: a later typed text is no longer a rename
        controller.raise_on.pop("rename_environment")
        await d.message("Late Name")
        assert not any(c == ("rename_environment", "e-1", "Late Name") for c in controller.calls)

    drive(controller, body)


# --- slice 052: rename coexistence with the create flow + the reply keyboard (BT-05) -----


def test_rename_action_label_not_captured_as_name(controller) -> None:  # TS-07-01
    # An Envs / Home tap mid-rename is NOT captured as a name; the hub action runs, rename ends.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    controller.capacity_view = _capacity_view()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.message("Envs")  # action-bar tap mid-rename
        assert ("list_environments",) in controller.calls  # the hub action ran
        assert not any(c == ("rename_environment", "e-1", "Envs") for c in controller.calls)
        # rename ended: a later typed text is no longer captured as a name
        await d.message("late name")
        assert not any(c == ("rename_environment", "e-1", "late name") for c in controller.calls)

    drive(controller, body)


def test_rename_create_tap_abandons_and_enters_create(controller) -> None:  # TS-07-02
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.message("Create")  # the reply-keyboard Create tap mid-rename
        assert ("recent_repos",) in controller.calls  # the create entered (recents picker shown)
        assert "0" in _pick_indices(d.rec.last_callback_data())
        assert not any(c == ("rename_environment", "e-1", "Create") for c in controller.calls)

    drive(controller, body)


def test_create_works_alongside_rename_when_no_rename_active(controller) -> None:  # TS-07-03
    # With no rename in progress, the create runs unchanged (recents → typed search → pick).
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")  # typed search routes to search_repos, not rename
        assert ("search_repos", "desin") in controller.calls
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)  # a fuzzy match → confirm
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)  # confirm-create
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls

    drive(controller, body)


def test_rename_create_handoff_routes_followup_text_to_create(controller) -> None:  # TS-07-07 / M1
    # After a Create tap mid-rename (rename ENDed + the create entered + AWAITING_REPO seeded), a
    # typed name routes to the create's search_repos, NOT to rename_environment, and the stash is
    # gone.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.message("Create")  # hands off to the create, seeding AWAITING_REPO
        await d.message("desin")  # the follow-up typed text
        assert ("search_repos", "desin") in controller.calls  # routed to the create
        assert not any(c == ("rename_environment", "e-1", "desin") for c in controller.calls)
        # the rename stash was cleared — no orphaned rename state mis-captures the text.
        chat_data = d.app.chat_data[CHAT_ID]
        assert "rename_env" not in chat_data

    drive(controller, body)


# --- slice 220 (R5): leaving a live create/rename ends it --------------------------------
#
# The navigation rule as a class: anything that is not the live state's own affirmative next step
# ends the flow and drops what it held, while still doing what it says. Before this the update fell
# past the conversation into the global handlers, drew its screen, and left the flow alive holding
# its stash — so the next typed line was captured as a repo search or, worse, renamed immediately.


def test_menu_button_mid_create_abandons_and_renders_the_screen(controller) -> None:  # 220 V11
    # A button belonging to another screen (the m:ls « Back the top-level screens carry) is not the
    # create's next step: the env list renders AND the create is over.
    controller.recents = [repo_item("a/b")]
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Create")
        await d.tap(cb(render.CB_MENU, "ls"), message_id=70)
        assert ("list_environments",) in controller.calls  # the tap did what it says
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()
        assert "candidates" not in d.app.chat_data[CHAT_ID]  # the stash went with the flow
        await d.message("desinassist")  # no longer a fuzzy search
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_menu_button_mid_rename_abandons_and_renders_the_screen(controller) -> None:  # 220 V11
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.capacity_view = _capacity_view()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.tap(cb(render.CB_MENU, "cap"), message_id=80)
        assert ("capacity",) in controller.calls
        assert "Capacity" in _edits_on(d, 80)[-1]["text"]
        assert "rename_env" not in d.app.chat_data[CHAT_ID]
        await d.message("late name")
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        assert d.live().view == CAPACITY  # the live view re-sent, not a rename

    drive(controller, body)


def test_env_card_tap_mid_create_abandons_and_shows_the_detail(controller) -> None:  # 220 V11
    # AWAITING_REPO is the one state that does not register ^e:, so an env card left on screen from
    # before the create is exactly the class this closes.
    controller.recents = [repo_item("a/b")]
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.message("Create")
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=90)
        assert "<b>My Env</b>" in _edits_on(d, 90)[-1]["text"]  # the detail rendered
        assert "candidates" not in d.app.chat_data[CHAT_ID]
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_ls_command_mid_create_abandons_and_runs(controller) -> None:  # 220 V11
    controller.recents = [repo_item("a/b")]
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("Envs")
        assert ("list_environments",) in controller.calls
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


@pytest.mark.parametrize("command", ["/ls", "/capacity", "/clients", "/help", "/create", "/x", "/"])
def test_a_command_mid_rename_re_sends_the_prompt_and_keeps_waiting(controller, command) -> None:
    # 241 §3.1: a command other than /start names no screen, mid-flow as from idle — the prompt is
    # re-sent below it, the one it replaces is deleted, and the next line typed is still the name.
    # The re-sent prompt is the rename's own: its Clear lands the card on it.
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        prompt = _edits_on(d, 80)[-1]
        await d.message(command)
        [resent] = d.rec.of("sendMessage")
        assert (resent["text"], _callback_data(resent)) == (prompt["text"], _callback_data(prompt))
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [80]
        assert d.live() == Live(
            SENT_MESSAGE_ID, EnvView("e-1", EnvList.active, EnvScreen.dialog, dialog=Dialog.rename)
        )
        assert d.app.chat_data[CHAT_ID]["rename_msg"] == SENT_MESSAGE_ID
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-1"), message_id=SENT_MESSAGE_ID)
        assert ("rename_environment", "e-1", "") in controller.calls
        assert d.live() == Live(SENT_MESSAGE_ID, _card("e-1"))

    drive(controller, body)


def test_a_typed_name_after_a_re_sent_rename_prompt_replaces_it(controller) -> None:
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("/frobnicate")  # the prompt re-sent as SENT_MESSAGE_ID
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [80, SENT_MESSAGE_ID]
        card = SENT_MESSAGE_ID + 1  # below the re-sent prompt
        assert d.live() == Live(card, _card("e-1"))

    drive(controller, body)


def test_an_unknown_command_mid_create_re_sends_the_picker_and_keeps_waiting(controller) -> None:
    # 241 §3.1: the picker comes back below the command under its own generation, so its rows still
    # resolve, and a typed line is still a search.
    controller.recents = [repo_item("a/b")]
    controller.matches = [scored("a/b", 1)]

    async def body(d) -> None:
        await d.message("Create")
        picker = d.rec.of("sendMessage")[-1]
        await d.message("/frobnicate")
        resent = d.rec.of("sendMessage")[-1]
        assert (resent["text"], _callback_data(resent)) == (picker["text"], _callback_data(picker))
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [FIRST_VIEW]
        token = _gen_token(_callback_data(resent))
        assert d.live() == Live(FIRST_VIEW + 1, CreateView(token))
        await d.tap(cb2(render.CB_REPO, token, "0"), message_id=FIRST_VIEW + 1)
        assert "Create an environment for <b>a/b</b>?" in d.rec.last_text()
        await d.message("/frobnicate")  # the confirm, re-sent, still creates
        token = _gen_token(d.rec.last_callback_data())
        await d.tap(cb2(render.CB_REPO_OK, token, "0"), message_id=FIRST_VIEW + 2)
        assert ("create_environment", "a/b") in controller.calls

    drive(controller, body)


def test_rename_tap_mid_create_abandons_and_enters_the_rename(controller) -> None:  # 220 V11
    # The mirror of the Create tap mid-rename (TS-07-02) and the one door the fallbacks cannot
    # reach: under allow_reentry the entry_points are checked before AWAITING_REPO's handlers, so
    # rename_entry claims the tap and has to drop the create's stash itself.
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.message("Create")
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=90)
        assert ("get_environment", "e-1") in controller.calls  # the rename prompt is up
        assert "candidates" not in d.app.chat_data[CHAT_ID]
        await d.message("My Env")  # the follow-up line is a NAME, not a repo search
        assert ("rename_environment", "e-1", "My Env") in controller.calls
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_older_env_card_tap_mid_rename_still_cancels_cleanly(controller) -> None:  # 220 V12
    # ^e: IS registered in AWAITING_NAME, so an env card from before the rename reaches
    # rename_cancel like the prompt's own « Back: the detail renders on the card that was tapped,
    # no rename is posted, and the flow ends. Behaviour to keep, not a door to close.
    controller.by_id = {
        "e-1": make_env("e-1", status=EnvStatus.running),
        "e-2": make_env("e-2", name="Other", status=EnvStatus.running),
    }

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME on e-1
        await d.tap(cb(render.CB_ENV, "e-2"), message_id=60)  # an older card, not the prompt
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        assert "<b>Other</b>" in _edits_on(d, 60)[-1]["text"]
        await d.message("late name")
        assert not any(c[0] == "rename_environment" for c in controller.calls)

    drive(controller, body)


def test_the_pickers_own_controls_survive_the_class_rule(controller) -> None:  # 220 V12
    # The fallbacks match only what AWAITING_REPO did not claim: the picker's pick and confirm
    # buttons still complete the create, unchanged.
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb(render.CB_REPO_BACK, tok), message_id=70)  # back to the picker
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls

    drive(controller, body)


# --- 241 §3.8/§4.3: an alert landing while the flow waits ends nothing --------------------
#
# In a chat that is both a UI chat and an alerts chat, an alert can land below a create or rename
# waiting on typed input. It is no answer to the flow and no door out of it: the prompt stays live,
# the typed line is still its answer, and the flow's own controls still act.

# CHAT_ID in both roles: the alerts land in the chat the flow is waiting in.
_BOTH_ROLES = {"alert_chat_ids": frozenset({CHAT_ID})}


def test_an_alert_landing_mid_rename_leaves_the_typed_name_live(controller) -> None:
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.notification_frame("e-1", "the agent needs you")
        assert [p["chat_id"] for p in d.rec.of("sendMessage")] == [CHAT_ID]  # it landed here
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_an_alert_landing_mid_rename_leaves_the_clear_tap_live(controller) -> None:
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.notification_frame("e-1", "the agent needs you")
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-1"), message_id=80)
        assert ("rename_environment", "e-1", "") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_an_alert_landing_mid_create_leaves_the_typed_search_live(controller) -> None:
    controller.recents = [repo_item("a/b")]
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")
        await d.notification_frame("e-1", "the agent needs you")
        await d.message("desinassist")
        assert ("search_repos", "desinassist") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_an_alert_landing_mid_create_leaves_the_confirm_live(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")
        tok = _picker_token(d)
        await d.tap(cb2(render.CB_REPO, tok, "0"), message_id=70)  # the confirm is up
        await d.notification_frame("e-1", "the agent needs you")
        await d.tap(cb2(render.CB_REPO_OK, tok, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_a_degraded_alert_landing_mid_rename_leaves_it_live(controller) -> None:
    # The verbatim send is rejected and the ping arrives ESCAPED instead: still an alert, still no
    # end to the flow.
    def reject_broken(endpoint: str, payload: dict) -> bool:
        return endpoint == "sendMessage" and "<broken>" in payload.get("text", "")

    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    rec = RecordingRequest(bad_request=reject_broken)

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.notification_frame("e-1", "build <broken> markup")
        sends = d.rec.of("sendMessage")
        assert len(sends) == 2  # the rejected verbatim attempt, then the degraded fallback
        assert "&lt;broken&gt;" in sends[1]["text"]  # what actually landed in the chat
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES), rec=rec)


def test_a_frame_for_an_env_never_rendered_here_sends_nothing_mid_rename(controller) -> None:
    # A frame only repaints: after a bot restart, or for an env created outside the bot, it sends
    # nothing into the chat the rename is waiting in.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        await d.state_frame(make_env("e-2", status=EnvStatus.running))  # never rendered here
        assert d.rec.of("sendMessage") == []
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_a_frame_of_the_renamed_env_does_not_end_the_rename(controller) -> None:  # 220 V13
    # A state transition of the env being renamed leaves the live prompt where it was — a frame
    # never repaints it — and ends nothing.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.starting))
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        edits_before = len(d.rec.of("editMessageText"))
        await d.state_frame(make_env("e-1", status=EnvStatus.running))
        assert len(d.rec.of("editMessageText")) == edits_before  # the prompt stands
        assert not d.rec.of("sendMessage")
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls

    drive(controller, body)


# --- slice 220 (R4): the create's « Back exits to the Environments list ------------------


def test_picker_back_mid_create_lands_on_the_list_and_ends_it(controller) -> None:  # 220 V08/V09
    # The button the picker actually rendered, tapped: it names the env list, the list is what the
    # operator lands on, and the create is over behind it — the class rule (R5) ends the flow, so
    # nothing typed afterwards is read as a repo search.
    controller.recents = [repo_item("a/b")]
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.message("Create")
        back = d.rec.last_callback_data()[-1]
        assert back == cb(render.CB_MENU, "ls")
        await d.tap(back, message_id=70)
        assert ("list_environments",) in controller.calls
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()
        assert "candidates" not in d.app.chat_data[CHAT_ID]
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


# --- slice 220 (R5) / 241 §3.8: a message that is not the operator typing the answer ---------
#
# The navigation rule's message class — the doors the command and callback fallbacks cannot reach.
# None of a message with no text, a forward or an edit is the operator entering the flow's answer
# and pressing send. A non-text message or a forward names no screen, so the live view — the flow's
# prompt — is re-sent below it and the flow keeps waiting; a forward's text is never taken as the
# answer. An edit is ignored. The typed line's own routes are untouched —
# `test_rename_capture_then_set` and `test_typed_text_during_create_triggers_fuzzy_search` are what
# pin that, through this same registration; the action-bar labels likewise, in
# `test_action_bar_envs_mid_create_abandons_and_lists`.

_FOREIGN_MESSAGES = [
    pytest.param(lambda d: d.photo(), id="non-text"),
    pytest.param(lambda d: d.forwarded("Forwarded Name"), id="forward"),
]


@pytest.mark.parametrize("deliver", _FOREIGN_MESSAGES)
def test_a_foreign_message_mid_rename_re_sends_the_prompt_and_keeps_waiting(
    controller, deliver
) -> None:  # 220 V14 / 241 V26
    # The forward is the reason this is V14: it once reached rename_environment with its own text
    # as the new name, immediately, nothing in between.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # AWAITING_NAME
        prompt = d.rec.held()[80].payload
        await deliver(d)
        assert not any(c[0] == "rename_environment" for c in controller.calls)
        again = d.rec.held()[SENT_MESSAGE_ID].payload
        assert again["text"] == prompt["text"]  # the prompt again, below what arrived
        assert again["reply_markup"] == prompt["reply_markup"]
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert not any("cancelled" in p["text"] for p in d.rec.sends)

        await d.message("My Env")  # the flow kept waiting
        assert ("rename_environment", "e-1", "My Env") in controller.calls
        assert d.live().view == _card("e-1")

    drive(controller, body)


@pytest.mark.parametrize("deliver", _FOREIGN_MESSAGES)
def test_a_foreign_message_mid_create_re_sends_the_picker_and_keeps_waiting(
    controller, deliver
) -> None:  # 220 V11 / 241 V26
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("Create")  # AWAITING_REPO
        prompt = d.live().message_id
        picker = d.rec.held()[prompt].payload
        await deliver(d)
        assert not any(c[0] == "search_repos" for c in controller.calls)
        again = d.live().message_id
        assert again != prompt
        assert d.rec.held()[again].payload["text"] == picker["text"]
        assert d.rec.held()[again].payload["reply_markup"] == picker["reply_markup"]
        assert list(d.rec.held()) == [again]

        await d.message("desinassist")  # the flow kept waiting
        assert ("search_repos", "desinassist") in controller.calls

    drive(controller, body)


@pytest.mark.parametrize("text", ["an earlier line, corrected", "Envs", "Home", "/start", "/x"])
def test_an_edited_message_mid_flow_is_ignored(controller, text: str) -> None:  # 241 V26
    # An edit reaches no route, inside a flow as outside one: not the capture, not the hub labels
    # (an edit is not a tap on the action bar), not the command fallback. Nothing is called,
    # nothing is written, and the flow keeps waiting.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        calls, sent = len(controller.calls), len(d.rec.calls)
        await d.edited(text)
        assert len(controller.calls) == calls
        assert d.rec.calls[sent:] == []
        await d.message("My Env")
        assert ("rename_environment", "e-1", "My Env") in controller.calls

    drive(controller, body)


def test_an_edited_message_mid_create_is_ignored(controller) -> None:  # 241 V26
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("Create")
        sent = len(d.rec.calls)
        await d.edited("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert d.rec.calls[sent:] == []
        await d.message("desinassist")
        assert ("search_repos", "desinassist") in controller.calls

    drive(controller, body)


# --- 241 §3.8: typed input answered below, the prompt deleted --------------------------------
#
# The transport refuses every edit of a message sent carrying the reply keyboard (#301, conftest's
# RecordingRequest), which is what the two regression pins below lean on.


def test_search_delivers_matches_even_when_bar_messages_reject_edits(controller) -> None:  # CT-08
    # The #301 regression pin: the transport REJECTS any editMessageText aimed at a message that
    # was sent carrying the reply keyboard — the live failure ("Message can't be edited"). The
    # search must still deliver its matches, and nothing reaches on_error.
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")
        picker = d.rec.of("sendMessage")[-1]
        assert "Matches" in picker["text"]
        assert "0" in _pick_indices(_callback_data(picker))
        assert not any("Something went wrong" in s["text"] for s in d.rec.sends)

    drive(controller, body)


def test_rename_delivers_the_card_even_when_bar_messages_reject_edits(controller) -> None:  # CT-08
    # The rename twin (#301's latent half, CT-05): with edits of bar-carrying messages rejected, a
    # successful typed rename still sends the env card and deletes the prompt, and nothing reaches
    # on_error.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("My Env")
        card = d.rec.of("sendMessage")[-1]
        assert "<b>My Env</b>" in card["text"]  # the card arrived
        assert 80 not in d.rec.held()  # the prompt it replaces was deleted
        assert not any("Something went wrong" in s["text"] for s in d.rec.sends)

    drive(controller, body)


def test_a_typed_rename_sends_the_card_below_the_name_and_deletes_the_prompt(
    controller,
) -> None:  # V26 / spec §3.8
    # The card with the new name is sent below the typed name — silent, with no reply keyboard and
    # no "Renaming…" placeholder ahead of it — and the prompt it replaces is deleted. The card is
    # the live message, so a later frame edits it.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)  # prompt edited onto the detail
        await d.message("My Env")

        assert len(d.rec.of("sendMessage")) == 1  # the card, and nothing else
        card = d.rec.of("sendMessage")[-1]
        assert "<b>My Env</b>" in card["text"]
        assert "Renamed" not in card["text"]
        assert cb(render.CB_RENAME, "e-1") in _callback_data(card)  # the card's inline keyboard
        assert RecordingRequest.reply_keyboard(card) is None
        assert card["disable_notification"] is True
        assert _deleted(d) == [80]
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, _card("e-1"))
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))
        assert d.rec.of("editMessageText")[-1]["message_id"] == SENT_MESSAGE_ID

    drive(controller, body)


def test_a_typed_rename_sends_nothing_before_the_controller_call(controller) -> None:  # V26
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        at_call = _sends_when_called(d, controller, "rename_environment")
        await d.message("My Env")

        assert at_call == [[]]  # the rename fired, with no placeholder sent ahead of it

    drive(controller, body)


def test_rename_typed_deletes_the_prompt_the_card_replaces(controller) -> None:  # V06 / V19
    # The card sent below the typed name is the live message, so the prompt it replaces is deleted
    # and nothing of it is left to tap: its `Clear` is dead once the conversation ENDed, and its
    # `« Back` would make the stale prompt live again. The operator's typed name stays.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("My Env")
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [80]
        assert 80 not in d.rec.held()
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # only the prompt's own render
        assert d.live() == Live(SENT_MESSAGE_ID + 1, _card("e-1"))


def test_rename_clear_edits_the_card_into_the_tapped_prompt(controller) -> None:  # CT-08 / V26
    # `Clear` is a tap that routes into the same _do_rename, and it keeps editing the tapped prompt
    # in place — no extra message, nothing deleted (nothing was superseded).
    controller.by_id = {"e-1": make_env("e-1", name="My Env", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-1"), message_id=80)
        assert ("rename_environment", "e-1", "") in controller.calls
        assert d.rec.of("sendMessage") == []
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # card edited in place
        assert d.live() == Live(80, _card("e-1"))  # the tapped card stays live

    drive(controller, body)


@pytest.mark.parametrize(
    "tap",
    [cb(render.CB_SESSIONS, "e-1"), cb(render.CB_START, "e-1"), cb(render.CB_ENV, "e-1")],
)
def test_button_flows_send_no_message(controller, tap: str) -> None:  # CT-08
    # A representative lifecycle tap, a sub-view tap, and plain env-detail nav each edit the tapped
    # card in place and add no message of their own.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}

    async def body(d) -> None:
        await d.tap(tap, message_id=80)
        assert d.rec.of("sendMessage") == []
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80

    drive(controller, body)


def test_rename_flow_posts_no_action_bar_workaround_message(controller) -> None:  # CT-09
    # The regression guard for the deleted workaround (render.action_bar / R11 / #112): the rename
    # posts no standalone "Use the action bar below." message anywhere.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("My Env")
        assert not any("action bar below" in s["text"] for s in d.rec.sends)

    drive(controller, body)


def test_any_other_rename_refusal_sends_the_card_below_under_the_banner_and_ends(
    controller,
) -> None:  # V25 / V26
    # A refusal that is not a name-conflict ends the flow, and the env's card — fetched again — is
    # sent below the typed name under the refusal, replacing the prompt: no "Rename not applied."
    # is left behind, and a name typed afterwards is no rename.
    error = invalid_config_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.message("My Env")

        assert len(d.rec.of("sendMessage")) == 1
        card = render.env_detail(make_env("e-1", status=EnvStatus.running))
        shown = d.rec.held()[SENT_MESSAGE_ID].payload
        assert shown["text"] == _bannered(render.refusal(error.problem), card.text)
        assert _callback_data(shown) == [b.callback_data for row in card.buttons for b in row]
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]  # the prompt is deleted
        assert d.live() == Live(SENT_MESSAGE_ID, _card("e-1"))
        assert "rename_env" not in d.app.chat_data[CHAT_ID]

        await d.message("Another Name")  # the flow ended: an idle re-send, not a rename
        assert ("rename_environment", "e-1", "Another Name") not in controller.calls

    drive(controller, body)


def test_a_refused_clear_edits_the_card_into_the_prompt_under_the_banner(controller) -> None:
    # V25 — the tapped twin: a Clear refused re-renders the env's card in place under the refusal
    # and ends the flow.
    error = invalid_config_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-1"), message_id=80)
        card = render.env_detail(make_env("e-1", status=EnvStatus.running))
        assert d.rec.held()[80].text == _bannered(render.refusal(error.problem), card.text)
        assert d.rec.of("sendMessage") == []
        assert d.live() == Live(80, _card("e-1"))
        assert "rename_env" not in d.app.chat_data[CHAT_ID]

    drive(controller, body)


def test_a_rename_refusal_whose_card_cannot_be_fetched_lands_on_home(controller) -> None:  # V25
    # The card is fetched again, and the controller that refused the rename may refuse that too:
    # the refusal then lands where any refusal lands whose view is spent — Home, below the name,
    # since the flow has ended and the prompt's Clear would answer nothing.
    error = controller_down_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        controller.raise_on["get_environment"] = error
        await d.message("My Env")
        assert d.rec.held()[SENT_MESSAGE_ID].text == _bannered(
            render.refusal(error.problem), render.home().text
        )
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, HOME)
        assert "rename_env" not in d.app.chat_data[CHAT_ID]

    drive(controller, body)


def test_a_rename_refused_for_an_env_gone_lands_on_the_env_list(controller) -> None:  # V05 / V26
    # The env deleted under the rename: its gone frame has backed the prompt out onto the env list,
    # so the refusal lands on that list — re-sent below the name — never on a card for an env that
    # no longer exists.
    error = ControllerError(404, Problem(type="not-found", title="No such environment", status=404))
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = error

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running), make_env("e-2"))
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await d.gone_frame("e-1")
        assert d.live() == Live(80, EnvListView(EnvList.active))
        listing = d.rec.held()[80].text
        calls_before = len(controller.calls)

        await d.message("My Env")
        assert controller.calls[calls_before:] == [("rename_environment", "e-1", "My Env")]
        assert d.rec.held()[SENT_MESSAGE_ID].text == _bannered(
            render.refusal(error.problem), listing
        )
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))
        assert "rename_env" not in d.app.chat_data[CHAT_ID]

    drive(controller, body)


def test_rename_name_conflict_leaves_the_prompt_live(controller) -> None:
    # The counterpart: a name-conflict stays in AWAITING_NAME — the prompt comes back below under
    # the refusal rather than being edited in place, and the operator's next typed name is a retry.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["rename_environment"] = name_conflict_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        edits_before = len(_edits_on(d, 80))
        await d.message("Taken")
        assert len(_edits_on(d, 80)) == edits_before  # the prompt was left untouched

    drive(controller, body)


# --- slice 052: GET-failure-before-confirm + capacity labels ----------------------------


def test_confirm_get_failure_renders_inline_no_confirm(controller) -> None:  # TS-07-05 / V25
    # A GET failure when resolving a confirm-dialog label re-renders the card tapped under the
    # refusal and shows no confirm (no lifecycle call either).
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        card = d.rec.held()[80].payload
        controller.raise_on["get_environment"] = admission_error()
        await d.tap(cb(render.CB_DELETE, "e-1"), message_id=80)
        shown = d.rec.held()[80].payload
        assert shown["text"] == _bannered(render.refusal(admission_error().problem), card["text"])
        assert shown["reply_markup"] == card["reply_markup"]  # the card's own buttons, no confirm
        assert d.rec.of("sendMessage") == []
        assert d.live() == Live(80, _card("e-1"))
        assert not any(c[0] == "delete_environment" for c in controller.calls)

    drive(controller, body)


def test_restart_get_failure_before_the_confirm_fires_no_restart(controller) -> None:  # TS-07-09
    # A GET failure while labelling the restart confirm refuses and fires NO restart: the confirm
    # is never shown, so nothing can be tapped through to the verb.
    controller.raise_on["get_environment"] = admission_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESTART, "e-1"), message_id=80)
        assert "5/5" in d.rec.held()[80].text  # the refusal's banner
        assert cb(render.CB_RESTART_OK, "e-1") not in d.rec.last_callback_data()  # no confirm
        assert not any(c[0] == "restart_environment" for c in controller.calls)

    drive(controller, body)


def test_capacity_labels_named_env_and_falls_back_for_missing(controller) -> None:  # TS-07-06
    # The capacity handler ALSO lists environments to build an env_id→label map; a named env in the
    # list shows its name in the capacity row, while a capacity env absent from the list falls back
    # to its env_id.
    from kubecoder_contracts import CapacityEnvironment, CapacityView

    controller.list_result = [make_env("e-1", name="My Env", status=EnvStatus.running)]
    controller.capacity_view = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="56Gi",
        running_environments=2,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(
                env_id="e-1", status=EnvStatus.running, committed_memory="8Gi", used_memory="2Gi"
            ),
            CapacityEnvironment(env_id="e-2", status=EnvStatus.running, committed_memory="8Gi"),
        ],
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "cap"), message_id=80)
        assert ("capacity",) in controller.calls
        assert ("list_environments",) in controller.calls  # also lists to build the label map
        text = d.rec.last_text()
        assert "• My Env — running — 2.0Gi / 8.0Gi" in text  # named label, usage / limits
        assert "• e-2 — running — 8.0Gi" in text  # falls back to env_id; no sample → limits only

    drive(controller, body)


def test_capacity_usage_unavailable_still_reaches_the_operator(controller) -> None:  # R7 / CT-07
    # The day-one path: the controller's metrics read failed, so every usage field is null. The tap
    # still renders a full view — no refusal, no blank message, no error notice.
    from kubecoder_contracts import CapacityEnvironment, CapacityView

    controller.list_result = [make_env("e-1", name="My Env", status=EnvStatus.running)]
    controller.capacity_view = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        committed_memory="56Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(env_id="e-1", status=EnvStatus.running, committed_memory="8Gi"),
        ],
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "cap"), message_id=80)
        text = d.rec.last_text()
        assert "Memory usage: unavailable · total <b>60.0Gi</b>" in text
        assert "Running environments: <b>1</b> / <b>5</b>" in text  # the gate's pair is not metrics
        assert "• My Env — running — 8.0Gi" in text  # per-env limits still render

    drive(controller, body)


# --- D165: the proactive issues notification + bulk cleanup ------------------------------


def _cleaned_env(env_id: str = "e-1", *, name: str | None = None) -> RepoCleanupResult:
    """What the controller returns from a successful bulk cleanup: the copies are gone, so the
    dead-weight warning is no longer derived and nothing is pending."""
    env = make_env(env_id, name=name, status=EnvStatus.running)
    return RepoCleanupResult(**dict(env), removed_copies=[])


def test_arrival_at_running_with_cleanup_pending_alerts(controller) -> None:
    # CT-15 — the proactive trigger SURVIVES D165 and moves to what the bot observes: an env the
    # bot watches ARRIVE at running with a cleanup pending still posts unsolicited. The detail-card
    # render is unchanged (edits the live card), and a separate alert carries the issues +
    # the one Clean up control, in the alerts chat.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.starting))
        _card_on(d, 77, "e-1")
        env = make_env(
            "e-1",
            status=EnvStatus.running,
            issues=[dead_weight_issue("pvginkel/Shared")],
            cleanup_pending=True,
        )
        await d.state_frame(env)
        # the arrival's detail-card render is unchanged (edited in place on the live card)
        edits = d.rec.of("editMessageText")
        assert edits[-1]["message_id"] == 77
        assert "Running" in edits[-1]["text"]
        # the alert: the issues, rendered generically, plus ONE control — never in the UI chat
        sends = d.rec.of("sendMessage")
        assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
        assert not sends[0].get("disable_notification")  # LOUD
        rows = (sends[0]["reply_markup"] or {}).get("inline_keyboard", [])
        data = [b["callback_data"] for row in rows for b in row if "callback_data" in b]
        assert data == [cb(render.CB_CLEANUP, "e-1")]
        assert [b["text"] for row in rows for b in row] == ["Clean up"]
        assert "Leftover repository copies" in sends[0]["text"]  # the issue's own prose
        assert "pvginkel/Shared" in sends[0]["text"]  # …which names the copies
        # the alert is never made live — the detail card stays the live message
        assert d.live() == Live(77, _card("e-1"))
        # and nothing is stashed per chat: the Clean up carries the env id inline, so there is
        # nothing for a tap to resolve (the retired per-copy tree is what needed a stash)
        assert not d.app.chat_data[CHAT_ID]
        assert not d.app.chat_data[ALERT_CHAT_ID]

    drive(controller, body)


def test_cleanup_alert_goes_to_every_alerts_chat(controller) -> None:  # CT-15
    # "Unsolicited to EVERY alerts chat" — the fan-out is part of the surviving trigger, and a
    # single-chat harness would let a regression to "one chat only" pass unnoticed.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        env = make_env(
            "e-1",
            status=EnvStatus.running,
            issues=[dead_weight_issue()],
            cleanup_pending=True,
        )
        await d.state_frame(env)
        # Select on the CONTROL, not on the text: the env card renders the same issue prose (whose
        # detail names Clean up), so a text match would also pick up the event broadcast.
        notifications = [
            s
            for s in d.rec.of("sendMessage")
            if cb(render.CB_CLEANUP, "e-1") in str(s.get("reply_markup", ""))
        ]
        assert sorted(s["chat_id"] for s in notifications) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])

    drive(controller, body, settings=settings)


def test_arrival_without_cleanup_pending_no_notification(controller) -> None:  # CT-15
    # Nothing pending → no notification (only the live card's edit) — including for an env that
    # HAS issues but no actionable cleanup: the flag is the trigger, never the issue list.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.starting))
        _card_on(d, 77, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.running))
        assert d.rec.of("sendMessage") == []  # no standalone notification produced
        noisy = make_env("e-1", status=EnvStatus.running, issues=[env_issue(title="Pod restarted")])
        await d.state_frame(noisy)
        assert d.rec.of("sendMessage") == []  # a warning alone does not trigger the broadcast

    drive(controller, body)


def test_cleanup_notification_fires_once_per_observed_arrival(controller) -> None:  # CT-15 / CT-22
    # The arrival is the trigger, so a detail re-render of an env the bot ALREADY holds at running
    # produces none — it reaches a `cleanup_pending` env on every detail change and would otherwise
    # repost the untracked notification each time. One arrival, one notification.
    async def body(d) -> None:
        _card_on(d, 77, "e-1")
        env = make_env(
            "e-1",
            status=EnvStatus.running,
            issues=[dead_weight_issue()],
            cleanup_pending=True,
        )
        await d.state_frame(env)  # the arrival: one notification
        assert len(d.rec.of("sendMessage")) == 1
        await d.state_frame(env)  # already held at running: none
        assert len(d.rec.of("sendMessage")) == 1

    drive(controller, body)


def test_first_build_reaching_ready_gets_the_cleanup_notice(controller) -> None:  # CT-15
    # The resume-only narrowing went with the controller's desired-op read: a FIRST build arriving
    # at running over a repo carrying dead weight now gets the notice too. Accepted widening.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.provisioning))
        env = make_env(
            "e-1",
            status=EnvStatus.running,
            issues=[dead_weight_issue()],
            cleanup_pending=True,
        )
        await d.state_frame(env)
        notices = [
            p
            for p in d.rec.of("sendMessage")
            if cb(render.CB_CLEANUP, "e-1") in str(p.get("reply_markup", ""))
        ]
        assert len(notices) == 1

    drive(controller, body)


async def _open_issues(d, *, env_id="e-1", name=None):
    """Send the cleanup alert via its production entry point — a ``state`` frame arriving at running
    with a cleanup pending (events.py). No chat has a live message, so the alert is a fresh send
    only (no edits), keeping later in-place re-render / refusal assertions clean."""
    env = make_env(
        env_id,
        name=name,
        status=EnvStatus.running,
        issues=[dead_weight_issue()],
        cleanup_pending=True,
    )
    await d.state_frame(env)


def test_cleanup_tap_calls_the_bulk_action_and_rerenders(controller) -> None:  # CT-15/CT-16 / V30
    # One tap, no confirm step: Clean up calls the env-level bulk action (env id only — there is no
    # copy to select any more) and re-renders the alert in place from the returned env, which no
    # longer carries the warning or the control.
    controller.cleanup_returns = _cleaned_env(name="My Env")

    async def body(d) -> None:
        await _open_issues(d, name="My Env")
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"), on=d.rec.of("sendMessage")[-1])
        assert ("cleanup_repo", "e-1") in controller.calls
        assert not any(c[0] == "get_environment" for c in controller.calls)  # no fresh GET
        edit = d.rec.of("editMessageText")[-1]
        assert (edit["chat_id"], edit["message_id"]) == (ALERT_CHAT_ID, 90)  # in place
        assert d.rec.last_callback_data() == []  # terminal — the control is gone
        assert "Leftover repository copies" not in edit["text"]  # …and so is the warning
        assert "My Env" in edit["text"]

    drive(controller, body)


def test_cleanup_tap_on_an_env_with_nothing_left_is_success(controller) -> None:  # CT-15
    # The action is idempotent: a stale tap on an env whose copies are already gone is a 200 with
    # the env unchanged, which the bot must render as the terminal, NOT as an error.
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        await _open_issues(d)
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"))
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"))  # tapped again, nothing left
        assert [c for c in controller.calls if c[0] == "cleanup_repo"] == [
            ("cleanup_repo", "e-1"),
            ("cleanup_repo", "e-1"),
        ]
        assert "No outstanding issues." in d.rec.last_text()
        assert "<blockquote>" not in d.rec.last_text()  # rendered as success, not a refusal

    drive(controller, body)


def test_cleanup_notification_is_never_tracked(controller) -> None:  # CT-16
    # The alert is a fresh send, and neither it nor the Clean up re-render becomes the live message:
    # the env's card stays live, so the stream's repaints keep landing on it.
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        _card_on(d, 77, "e-1")
        await _open_issues(d)
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"))
        assert d.live() == Live(77, _card("e-1"))  # still the detail card, not 90

    drive(controller, body)


def test_a_cleanup_refusal_is_bannered_onto_the_alert_and_keeps_its_button(controller) -> None:
    # V30 — a 409 (a copy whose on-disk location the controller refuses to delete) is edited into
    # the alert as a banner above its content, with Clean up kept so a retry works; no fresh
    # message. Tapped again and refused again, the banner is replaced, not stacked; a retry that
    # succeeds clears it with the terminal.
    error = repo_cleanup_conflict_error()
    controller.raise_on["cleanup_repo"] = error

    async def body(d) -> None:
        await _open_issues(d)
        alert = d.rec.of("sendMessage")[-1]
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"), on=alert)
        assert ("cleanup_repo", "e-1") in controller.calls
        assert d.rec.of("sendMessage") == [alert]  # the refusal is no message of its own
        [edit] = d.rec.of("editMessageText")
        assert (edit["chat_id"], edit["message_id"]) == (ALERT_CHAT_ID, 90)
        banner = f"<blockquote>{render.refusal(error.problem)}</blockquote>\n"
        assert edit["text"].startswith(banner)
        assert render.without_banner(edit["text"]) == alert["text"]  # its content, untouched
        assert edit["reply_markup"] == alert["reply_markup"]  # Clean up stays

        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"), on=edit)
        assert d.rec.of("editMessageText")[-1]["text"] == edit["text"]  # one banner, not two

        del controller.raise_on["cleanup_repo"]
        controller.cleanup_returns = _cleaned_env()
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"), on=d.rec.of("editMessageText")[-1])
        assert d.rec.last_text() == render.issues_notification(_cleaned_env()).text
        assert d.rec.last_callback_data() == []

    drive(controller, body)


def test_cleanup_tap_after_a_bot_restart_still_acts_on_the_right_env(controller) -> None:  # D146
    # What the D146 narrowing rests on. The retired per-copy Delete carried only <envtok>:<index>,
    # so a tap whose per-chat stash was gone (a bot restart drops chat_data) could not recover the
    # env id and had to degrade to a non-env-specific recovery. Clean up carries the env id INLINE
    # — with chat_data empty it still acts, and it still acts on the env the operator saw.
    controller.cleanup_returns = _cleaned_env("env-a")

    async def body(d) -> None:
        assert d.app.chat_data[ALERT_CHAT_ID] == {}  # no stash at all — the post-restart state
        await _tap_alert(d, cb(render.CB_CLEANUP, "env-a"))
        assert ("cleanup_repo", "env-a") in controller.calls
        assert "env-a" in d.rec.last_text()  # the terminal, no recovery screen

    drive(controller, body)


def test_cleanup_never_acts_on_another_env(controller) -> None:  # D146 cross-env
    # Two envs' alerts in one chat: a stale env-A Clean up tapped after env B's alert rendered
    # still targets env A. There is no shared slot to mis-resolve through — the env id is in the
    # callback_data — so the wrong-env hazard the token stash existed to close cannot arise.
    controller.cleanup_returns = _cleaned_env("env-a")

    async def body(d) -> None:
        await _open_issues(d, env_id="env-a")
        await _open_issues(d, env_id="env-b")
        await _tap_alert(d, cb(render.CB_CLEANUP, "env-a"))
        assert ("cleanup_repo", "env-a") in controller.calls
        assert not any(c == ("cleanup_repo", "env-b") for c in controller.calls)

    drive(controller, body)


@pytest.mark.parametrize("verb", ["dw", "dwok", "dwbk"])
def test_retired_deadweight_verbs_are_gone(verb: str) -> None:  # CT-16
    # The bespoke tree is RETIRED, asserted directly rather than by tapping a retired verb and
    # watching nothing happen: an unknown verb is already a silent no-op (`_dispatch_callback`
    # falls off the end), so a behavioural test would pass on unretired code too.
    #
    # The load-bearing assertion is the SLUG one: the dispatcher routes on `render.CB_DEADWEIGHT`,
    # not on the literal "dw", so an unretired branch necessarily keeps its constant alive here.
    slugs = {
        value
        for name in dir(render)
        if name.startswith("CB_") and isinstance((value := getattr(render, name)), str)
    }
    assert verb not in slugs


def test_the_bespoke_deadweight_tree_is_gone() -> None:  # CT-16
    # The rest of the tree, by name: the three renderers, the stash key, the stash resolver and the
    # three handlers. `inspect.getsource` catches what `hasattr` cannot — a surviving dispatcher
    # branch referencing a constant this module no longer defines would be an AttributeError at
    # runtime, but a leftover *comment* or dead helper would sail past an attribute check.
    for name in ("deadweight_notification", "deadweight_confirm", "deadweight_gone"):
        assert not hasattr(render, name)
    for name in (
        "_DEADWEIGHT_STASH",
        "_deadweight_ref",
        "_deadweight_confirm",
        "_deadweight_cleanup",
        "_deadweight_back",
    ):
        assert not hasattr(handlers, name)
    assert "DEADWEIGHT" not in inspect.getsource(handlers)
    assert "DEADWEIGHT" not in inspect.getsource(render)
    # and events.py no longer reaches across into the handler module for the retired stash
    assert "_DEADWEIGHT_STASH" not in inspect.getsource(events)
    assert "_stash_put" not in inspect.getsource(events)


def test_the_shared_stash_machinery_survives_the_retirement() -> None:  # CT-16
    # Only the dead-weight KEY and its 3-tuple usage go: `stash_put` / `stash_get` / `STASH_MAX`
    # and the session + launch-cwd stashes are still used by their own flows (exercised end-to-end
    # by the session and launch-cwd tests), so deleting the machinery would have broken them.
    assert stash.SESSION_STASH and stash.CWD_CANDIDATES
    assert callable(stash.stash_put) and callable(stash.stash_get)
    assert stash.STASH_MAX > 0


# --- #349 (R3): the restart alert --------------------------------------------------------


def test_restart_alerts_naming_env_and_reason(controller) -> None:  # BT-01
    # An env the bot holds as a clean running pod restarts under it → one alert, in the alerts
    # chat, in the one-line shape, with no control; the UI chat gets nothing.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running, name="My Env"))
        await d.state_frame(restarted_env("e-1", reason="OOMKilled", exit_code=137))
        (alert,) = d.rec.of("sendMessage")
        assert alert["chat_id"] == ALERT_CHAT_ID
        assert alert["text"] == "🔁 e-1 restarted: OOMKilled (exit 137)"
        assert "reply_markup" not in alert  # no Open: no alert navigates

    drive(controller, body)


def test_restart_edits_the_card_and_still_alerts_the_reason(controller) -> None:  # BT-01 / #349
    # A live card → it is edited in place, with the env's own status word, and the restart
    # still reaches the operator as an alert: the transient fact is the point of it (R3).
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running))
        _card_on(d, 88, "e-1")
        await d.state_frame(restarted_env("e-1", reason="Evicted", exit_code=None))
        edits = d.rec.of("editMessageText")
        assert edits[-1]["message_id"] == 88
        text = edits[-1]["text"]
        assert "Running" in text  # the env's own status word…
        assert "Restarted" not in text  # …never a pushed restart word
        assert "Evicted" not in text  # the reason is the alert's, never the card's (#349)
        # slice-013 invariant: header emoji stays the running status emoji (keyed on env.status),
        # and no per-frame ♻️ glyph is introduced.
        assert render._STATUS_EMOJI[EnvStatus.running] in text
        assert "♻️" not in text
        sends = d.rec.of("sendMessage")
        assert [p["text"] for p in sends] == ["🔁 e-1 restarted: Evicted"]  # no exit code
        # the alert is never made live — the env's card is still the message the repaints
        # follow, so the next frame does not overwrite this one
        assert d.live() == Live(88, _card("e-1"))

    drive(controller, body)


def test_clean_restart_reporting_no_reason_announces_nothing(controller) -> None:  # #349 / V20
    # The gate is the bot's, and it reads the pod facts on the snapshot it renders: a restart that
    # reports no reason is a clean one and says nothing to the operator. The card still re-renders
    # — it is a change like any other — but nothing is sent.
    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.running))
        _card_on(d, 88, "e-1")
        clean = make_env("e-1", status=EnvStatus.running).model_copy(
            update={"pod": PodInfo(phase="Running", ready=True, restart_count=1)}
        )
        await d.state_frame(clean)
        assert d.rec.of("sendMessage") == []
        assert "Running" in _edits_on(d, 88)[-1]["text"]

    drive(controller, body)


def test_sessions_cross_env_stop_never_acts_on_another_env(controller) -> None:  # D146 cross-env
    # The round-2 MAJOR: two envs' session lists rendered in one chat — the older one a message
    # the bot could not delete; a stale env-A Stop tapped after env B's list rendered must resolve
    # to env A's session (or miss) — NEVER stop_session on env B. The token-keyed stash keeps both
    # lists tappable and cross-env-safe.
    rec = RecordingRequest(bad_request=lambda endpoint, _: endpoint == "deleteMessage")

    async def body(d) -> None:
        tok_a = render.envtok("env-a")
        await d.sessions_frame("env-a", [make_session("sess-a")])
        await d.sessions_frame("env-b", [make_session("sess-b")])
        await d.tap(cb(render.CB_SESSIONS, "env-a"), message_id=80)  # render + stash env A's list
        await d.tap(cb2(render.CB_SESSION, tok_a, "0"), message_id=80)  # env A's session detail
        await d.tap(cb(render.CB_SESSIONS, "env-b"), message_id=90)  # render + stash env B's list
        # a stale env-A Stop (its token) after env B rendered → confirm names env A's session
        await d.tap(cb2(render.CB_SESSION_STOP, tok_a, "0"), message_id=80)
        assert "sess-a" in d.rec.last_text()  # env A's session, not env B's
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok_a, "0"), message_id=80)
        assert ("stop_session", "env-a", "sess-a") in controller.calls  # acted on env A
        assert not any(c == ("stop_session", "env-b", "sess-a") for c in controller.calls)
        assert not any(c[0] == "stop_session" and c[1] == "env-b" for c in controller.calls)

    drive(controller, body, rec=rec)


def test_sessions_stop_resolves_stash_not_a_fresh_reorder(controller) -> None:  # D146 wrong-item
    # The stash captures the list the operator SAW: whatever a fresh GET would now put at that row,
    # the index still resolves to the originally-tapped session, so the action hits the right item.
    # Live it is a membership change that shifts the rows — the worker sorts the list by name, so
    # the same membership always comes back in the same order; the swap below stands in for that
    # shift with the two rows the assertions can name.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("first"), make_session("second")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # render + stash [first, second]
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)  # row 0 = "first"
        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)
        # the held set moves under the stash — but nothing re-renders the LIST here, so the row
        # the operator is acting from is still the one that was stashed
        d.session_sets.observe("e-1", [make_session("second"), make_session("first")])
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "0"), message_id=80)
        # resolved off the stash → "first" (the row the operator saw), NOT "second" (now at row 0)
        assert ("stop_session", "e-1", "first") in controller.calls
        assert not any(c == ("stop_session", "e-1", "second") for c in controller.calls)

    drive(controller, body)


def test_sessions_lost_token_recovers_never_acts(controller) -> None:  # D146 post-restart / V25
    # A Stop confirmed with a token that has no stash (post-restart) can't recover the env, so it
    # lands on the env list under the expired banner and calls no controller op.
    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION_STOP_OK, render.envtok("e-1"), "0"), message_id=80)
        assert controller.calls == [("list_environments",)]
        assert d.rec.held()[80].text.startswith(_bannered(render.view_expired(), ""))
        assert d.live() == Live(80, EnvListView(EnvList.active))

    drive(controller, body)


def test_sessions_shrunk_list_index_degrades_within_env(controller) -> None:  # D146 within-env
    # A token HIT whose index is out of range of the *current* stash (a pushed set re-stashed a
    # shorter list under an open Sessions screen, then a stale button from the older, longer render
    # is tapped) degrades WITHIN that env — re-render its (now shorter) list — rather than
    # recovering or acting on the wrong item.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("a"), make_session("b"), make_session("c")])
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # render + stash 3 sessions
        await d.sessions_frame("e-1", [make_session("a")])  # the set shrank → re-stash [a] only
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "2"), message_id=80)  # stale row-2 tap
        # no stop happened; it re-rendered that env's current list, staying in-env
        assert controller.calls == []
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()

    drive(controller, body)


def test_sessions_negative_index_degrades_within_env_not_wraparound(controller) -> None:  # D146
    # A negative index is never emitted by a real button (rows are always ``str(i)`` for i >= 0),
    # but Python list indexing silently wraps a negative index to count from the end instead of
    # raising — so ``sessions[-1]`` would resolve to the LAST session rather than degrading. The
    # resolver must bounds-check explicitly (mirroring ``_deadweight_ref``) so an out-of-band
    # negative index degrades within the env (re-render its list) instead of silently acting on
    # an arbitrary session.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame(
            "e-1", [make_session("first"), make_session("second"), make_session("third")]
        )
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # render + stash the 3 sessions
        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "-1"), message_id=80)
        assert controller.calls == []  # never "third", and never an action at all
        # degraded within-env: the screen is that env's Sessions list again
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()

    drive(controller, body)


def test_pick_folder_negative_index_degrades_within_env_not_wraparound(controller) -> None:  # D146
    # Same wraparound hazard for the launch-cwd picker: a negative index must not silently resolve
    # to the last candidate (Python's ``cwds[-1]``) — it re-opens that env's picker instead.
    controller.cwds = ["DesignAssistant", "Other"]

    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)  # stash [DA, Other] for e-1
        await d.tap(cb2(render.CB_SESSION_CWD, tok, "-1"), message_id=80)
        assert not any(c[0] == "start_session" for c in controller.calls)  # never "Other"
        assert "Launch folder" in d.rec.last_text()  # re-opened that env's picker

    drive(controller, body)


# --- R1: controller transport failures reach the operator -------------------------------


def test_envs_controller_down_surfaces_feedback(controller) -> None:  # R1
    # A controller-down (wrapped transport failure) on Envs must render operator-visible feedback
    # inline rather than dying with a bare traceback.
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        await d.message("Envs")
        refusal = d.rec.of("sendMessage")[-1]
        assert "Controller unreachable" in refusal["text"]

    drive(controller, body)


def test_capacity_controller_down_surfaces_feedback(controller) -> None:  # R1 / V25
    # Home tapped, the controller down: Home re-renders under the refusal, its buttons kept.
    controller.raise_on["capacity"] = controller_down_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.tap(cb(render.CB_MENU, "cap"), message_id=80)
        shown = d.rec.held()[80].payload
        assert shown["text"] == _bannered(
            render.refusal(controller_down_error().problem), render.home().text
        )
        assert _callback_data(shown) == [
            b.callback_data for row in render.home().buttons for b in row
        ]
        assert d.live() == Live(80, HOME)

    drive(controller, body)


def test_action_hub_envs_controller_down_surfaces_feedback(controller) -> None:  # R1
    # The idle Envs action-bar tap routes through action_hub → _show_env_list; a controller-down
    # there now surfaces the refusal inline (action_hub catches ControllerError).
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        await d.message("Envs")
        refusal = d.rec.of("sendMessage")[-1]
        assert "Controller unreachable" in refusal["text"]

    drive(controller, body)


def test_callback_controller_down_renders_inline(controller) -> None:  # R1 (callback path)
    # The env-detail callback path (on_callback) catches ControllerError; a controller-down (503)
    # takes the banner the same as any other refusal — on Home, where no view is known for the
    # tapped message and Telegram handed back none of its content.
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "ls"), message_id=50)
        assert d.rec.held()[50].text == _bannered(
            render.refusal(controller_down_error().problem), render.home().text
        )
        assert d.rec.of("sendMessage") == []
        assert d.live() == Live(50, HOME)

    drive(controller, body)


def test_last_resort_error_handler_banners_the_view_tapped(controller) -> None:  # R1/R7 / V25
    # An otherwise-unhandled exception (a non-ControllerError) escapes on_callback; the last-resort
    # PTB error handler sets the generic "something went wrong" banner above the view the operator
    # tapped, its buttons kept, so the operator still gets feedback rather than a silent failure.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "ls"), message_id=50)
        listing = d.rec.held()[50].payload
        controller.raise_on["list_environments"] = RuntimeError("a bug")
        await d.tap(cb(render.CB_MENU, "ls"), message_id=50)
        shown = d.rec.held()[50].payload
        assert shown["text"] == _bannered(render.something_went_wrong(), listing["text"])
        assert shown["reply_markup"] == listing["reply_markup"]
        assert d.rec.of("sendMessage") == []  # no message of its own
        assert d.live() == Live(50, EnvListView(EnvList.active))

    drive(controller, body)


def test_the_last_resort_banner_after_a_send_goes_below_it(controller) -> None:  # V25
    # From a keyboard press, the live view is re-sent below it under the banner, and the live
    # message it replaces is deleted.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "ls"), message_id=50)
        listing = d.rec.held()[50].payload
        controller.raise_on["list_environments"] = RuntimeError("a bug")
        await d.message("Envs")
        shown = d.rec.held()[SENT_MESSAGE_ID].payload
        assert shown["text"] == _bannered(render.something_went_wrong(), listing["text"])
        assert shown["disable_notification"] is True
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))

    drive(controller, body)


def test_a_failure_writing_the_last_resort_banner_is_swallowed(controller) -> None:  # R1
    # The banner is best-effort: with every edit failing at the transport, the handler's own write
    # fails, so does the banner's, and nothing loops back into the error handler.
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    rec = RecordingRequest(fail_endpoints=frozenset({"editMessageText"}))

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "ls"), message_id=50)
        assert len(d.rec.of("editMessageText")) == 2  # the view, then the banner, both failed
        assert d.rec.of("sendMessage") == []

    drive(controller, body, rec=rec)


# --- R4: answer each callback query exactly once ----------------------------------------


def test_pick_repo_lost_stash_restarts_picker_answering_once(controller) -> None:  # R4
    # A stale repo button (its index no longer in the candidate list — the bot-restart shape)
    # restarts the picker instead of double-answering the query. The delegated create_entry does
    # NOT re-answer, so the query is answered exactly once and the recovery reaches the recents
    # re-fetch (which previously aborted on the second answer's BadRequest).
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("Create")  # stashes a 1-item candidate list, state AWAITING_REPO
        tok = _picker_token(d)
        # a live token but an out-of-range index (the bot-restart / shrunk-list shape) → restart,
        # via the explicit 0 <= i < len guard (never a negative-index wrap onto another candidate)
        await d.tap(cb2(render.CB_REPO, tok, "9"), message_id=70)
        assert controller.calls.count(("recent_repos",)) == 2  # the picker was restarted
        assert "0" in _pick_indices(d.rec.last_callback_data())  # recents picker shown again
        assert len(d.rec.answers) == 1  # answered exactly once (no re-answer on delegation)

    drive(controller, body)


def test_confirm_back_lost_stash_restarts_picker_answering_once(controller) -> None:  # R4
    # confirm_back on a lost candidate stash delegates to create_entry the same way — answered once.
    controller.recents = []  # the create stashes an empty candidate list

    async def body(d) -> None:
        await d.message("Create")  # AWAITING_REPO with an empty candidate list
        # a stale/foreign back token misses the current generation → restart
        await d.tap(cb(render.CB_REPO_BACK, "deadbeef"), message_id=70)
        assert controller.calls.count(("recent_repos",)) == 2  # the picker was restarted
        assert len(d.rec.answers) == 1  # answered exactly once

    drive(controller, body)


def test_answer_callback_failure_does_not_abort_flow(controller) -> None:  # R4/R7 CT-07
    # A failed answerCallbackQuery (the ack is best-effort) must not abort the handler — the tap
    # still renders the operator's view.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    rec = RecordingRequest(fail_endpoints=frozenset({"answerCallbackQuery"}))

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=60)
        assert d.rec.answers  # the ack was attempted (and failed at the transport)
        edit = d.rec.of("editMessageText")[-1]
        assert edit["message_id"] == 60  # the env detail still rendered in place
        assert "e-1" in edit["text"]

    drive(controller, body, rec=rec)


# --- slice 085 §3: the typing indicator on long-running calls ---------------------------
#
# The indicator is deliberately NOT raised on a fast action (D174): Telegram gives a chat action a
# ~5s life and offers no way to take it down early, and the edit that answers most taps does not
# count as a "message arrival" that would clear it — so an action raised for a 200ms tap would
# strand a typing… line in the header with nothing running. These tests therefore come in two
# shapes: fast flows that must record NOTHING, and deliberately-slowed flows that must record the
# indicator. Both delays are shortened via monkeypatch rather than slept for real.


def _fast_forward(monkeypatch, *, delay: float = 0.005, interval: float = 0.01) -> None:
    """Shrink the indicator's two timers so a test can exercise the slow path in milliseconds. The
    module reads both inside ``_indicate``, so patching the constants genuinely takes effect."""
    monkeypatch.setattr(typing_indicator, "TYPING_START_DELAY_SECONDS", delay)
    monkeypatch.setattr(typing_indicator, "TYPING_INTERVAL_SECONDS", interval)


def _slow_search(controller, delay: float = 0.06):
    """Replace the fake's ``search_repos`` with one that takes ``delay`` seconds — a stand-in for
    the real ~15s repo search. It records through ``_record`` like every other fake method, so
    ``on_call`` observers still fire."""

    async def slow(q: str):
        controller._record(("search_repos", q))
        await asyncio.sleep(delay)
        return [scored("pvginkel/DesignAssistant", 2)]

    controller.search_repos = slow


def _slow_controller(controller, method: str, delay: float = 0.06):
    """Wrap an existing fake method so it takes ``delay`` seconds, keeping its recorded call tuple
    and return value. Used to slow a *tapped* flow, whose fakes have no bespoke override."""
    real = getattr(controller, method)

    async def slow(*a, **kw):
        result = await real(*a, **kw)
        await asyncio.sleep(delay)
        return result

    setattr(controller, method, slow)


def _first_index(d, *endpoints: str) -> int:
    """The position of the first recorded call to any of ``endpoints``, or a sentinel past the end
    when there is none — so an ordering assertion reads the same either way."""
    for i, ep in enumerate(d.rec.endpoints):
        if ep in endpoints:
            return i
    return len(d.rec.endpoints)


def test_a_slow_typed_search_shows_the_typing_action(controller, monkeypatch) -> None:
    # §3 (old #17): the ~15s repo search is the case this exists for.
    _fast_forward(monkeypatch)
    _slow_search(controller)

    async def body(d) -> None:
        await d.message("Create")
        before = len(d.rec.of("sendChatAction"))
        await d.message("desin")

        assert len(d.rec.of("sendChatAction")) > before
        assert d.rec.of("sendChatAction")[-1]["action"] == "typing"
        assert d.rec.of("sendChatAction")[-1]["chat_id"] == CHAT_ID

    drive(controller, body)


def test_a_slow_search_is_covered_by_the_typing_action(controller, monkeypatch) -> None:  # V26
    # Spec §3.8: no "Searching…" placeholder — the typing indicator is what covers a slow search,
    # raised while the controller answers and before the picker it then sends.
    _fast_forward(monkeypatch, delay=0.03, interval=0.01)
    _slow_search(controller, delay=0.12)

    async def body(d) -> None:
        await d.message("Create")
        base = len(d.rec.calls)
        await d.message("desin")

        endpoints = d.rec.endpoints[base:]
        assert "sendChatAction" in endpoints  # the slow search did raise it
        assert endpoints.index("sendChatAction") < endpoints.index("sendMessage")
        first_send = next(p for ep, p in d.rec.calls[base:] if ep == "sendMessage")
        assert first_send["text"].startswith("<b>Matches</b>")  # the picker is the first send

    drive(controller, body)


def test_a_slow_tapped_action_shows_the_typing_action_too(controller, monkeypatch) -> None:
    # §3 (old #44): session start is a TAP — the indicator is the only feedback it has while it
    # runs. This is the generalization ("always show it on long running
    # operations"), and the guard against implementing only the two typed examples.
    _fast_forward(monkeypatch)
    controller.session_op = _op()
    controller.cwds = []
    _slow_controller(controller, "list_session_cwds")

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)

        assert d.rec.of("sendChatAction")
        assert d.rec.of("sendChatAction")[0]["action"] == "typing"
        # the ack is no longer held behind a chat-action round-trip (D174): it goes first
        assert _first_index(d, "answerCallbackQuery") < _first_index(d, "sendChatAction")

    drive(controller, body)


def test_a_fast_action_raises_no_typing_action_at_all(controller, monkeypatch) -> None:
    # The other half of D174, and the reason the start delay exists. Telegram offers no way to take
    # a chat action down early, and the edit that answers a tap is not a message arrival — so an
    # action raised for a fast tap would sit in the header for the rest of the ~5s window with
    # nothing running. The delay is left at its production value here on purpose: this is the real
    # timing, not a shortened one.
    #
    # The transport is slowed a little so this is not vacuous. RecordingRequest.do_request never
    # awaits unless on_request is set, so a default-harness flow reaches no suspension point at all
    # and the ticker would not be scheduled even with the delay deleted — the test would pass for
    # the wrong reason. With a slow transport the loop yields on every Bot API call, so deleting the
    # start delay makes this fail (verified), which is what pins the delay as the mechanism.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def slow_transport(endpoint: str, payload: dict) -> None:
        await asyncio.sleep(0.01)

    async def body(d) -> None:
        d.rec.on_request = slow_transport
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # tapped, answered by an edit
        await d.message("Envs")  # typed command
        await d.message("Create")  # a controller call behind a conversation entry point
        await d.message("desin")  # the typed search, fast this time

        assert controller.calls  # the actions really did reach the controller
        assert d.rec.of("sendChatAction") == []

    drive(controller, body)


def test_a_slow_call_keeps_the_typing_action_alive(controller, monkeypatch) -> None:
    # Telegram drops a chat action after ~5s, so one send would cover only the first third of a
    # 15-second search. The cadence is shortened here rather than sleeping for real seconds.
    _fast_forward(monkeypatch)
    _slow_search(controller)

    async def body(d) -> None:
        await d.message("Create")
        before = len(d.rec.of("sendChatAction"))
        await d.message("desin")

        assert len(d.rec.of("sendChatAction")) - before >= 2  # re-issued during the call

    drive(controller, body)


def test_the_typing_action_stops_when_the_result_renders(controller, monkeypatch) -> None:
    # Nothing may outlive the call: no action after the result, and no ticker still firing once the
    # handler has returned. The result is anchored on the last sendMessage-OR-editMessageText so it
    # holds for both typed-flow shapes (the search's last write is the picker's fresh send, the
    # rename's the card's fresh send).
    _fast_forward(monkeypatch)
    _slow_search(controller)

    async def body(d) -> None:
        await d.message("Create")
        await d.message("desin")

        endpoints = d.rec.endpoints
        last_result = max(
            i for i, ep in enumerate(endpoints) if ep in ("sendMessage", "editMessageText")
        )
        last_action = max(i for i, ep in enumerate(endpoints) if ep == "sendChatAction")
        assert last_action < last_result

        settled = len(d.rec.of("sendChatAction"))
        await asyncio.sleep(0.05)  # several cadences — a leaked ticker would fire in here
        assert len(d.rec.of("sendChatAction")) == settled

    drive(controller, body)


def test_a_handler_that_calls_no_controller_shows_no_typing_action(controller, monkeypatch) -> None:
    # The checkable half of the exclusion list. Made non-vacuous by slowing the TRANSPORT: /start is
    # slow enough here to clear the start delay several times over, so a decorated start would
    # record an action. It reaches no controller, so it gets none.
    _fast_forward(monkeypatch)

    async def slow_transport(endpoint: str, payload: dict) -> None:
        await asyncio.sleep(0.03)

    async def body(d) -> None:
        d.rec.on_request = slow_transport
        await d.message("/start")
        await d.message("/start")

        assert controller.calls == []
        assert d.rec.of("sendChatAction") == []

    drive(controller, body)


def test_a_delegating_entry_point_shows_a_single_typing_action(controller, monkeypatch) -> None:
    # Some entry points delegate to each other (here confirm_back → create_entry on a lost
    # candidate stash), so the helper has to be re-entrant: the inner wrap must pass through rather
    # than stack a second ticker. Slowed so the indicator is actually raised — two overlapping
    # tickers on a ~0.01s cadence would show up as roughly double the sends.
    _fast_forward(monkeypatch, delay=0.005, interval=0.05)
    controller.recents = []  # the create stashes an empty candidate list
    _slow_controller(controller, "recent_repos", delay=0.03)

    async def body(d) -> None:
        await d.message("Create")
        before = len(d.rec.of("sendChatAction"))
        await d.tap(cb(render.CB_REPO_BACK, "deadbeef"), message_id=70)

        assert controller.calls.count(("recent_repos",)) == 2  # it really did delegate
        assert len(d.rec.of("sendChatAction")) == before + 1  # one indicator, not two

    drive(controller, body)


def test_a_failing_chat_action_does_not_abort_the_action(controller, monkeypatch) -> None:
    # Best-effort, never load-bearing (the _ack posture): a sendChatAction that fails at the
    # transport must not cost the operator their action.
    _fast_forward(monkeypatch)
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    _slow_controller(controller, "list_environments")
    rec = RecordingRequest(fail_endpoints=frozenset({"sendChatAction"}))

    async def body(d) -> None:
        await d.message("Envs")

        assert d.rec.of("sendChatAction")  # attempted (and failed at the transport)
        assert ("list_environments",) in controller.calls
        assert "Environments" in d.rec.of("sendMessage")[-1]["text"]  # the list still rendered
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # with its env button

    drive(controller, body, rec=rec)


def test_a_controller_refusal_still_refuses_and_leaks_no_ticker(controller, monkeypatch) -> None:
    # The indicator must not swallow, delay, or re-wrap a refusal — and the ticker still stops.
    _fast_forward(monkeypatch)
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        await d.message("Envs")
        assert "Controller unreachable" in d.rec.of("sendMessage")[-1]["text"]

        settled = len(d.rec.of("sendChatAction"))
        await asyncio.sleep(0.05)
        assert len(d.rec.of("sendChatAction")) == settled

    drive(controller, body)


def test_an_unhandled_exception_still_stops_the_typing_action(controller, monkeypatch) -> None:
    # The other exception path: an unset capacity_view makes the render raise a
    # non-ControllerError, which escapes on_callback's typed catch to the last-resort error
    # handler. The indicator is taken down in a finally, so it comes down here too.
    _fast_forward(monkeypatch)

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "cap"), message_id=80)
        assert "Something went wrong" in d.rec.held()[80].text

        settled = len(d.rec.of("sendChatAction"))
        await asyncio.sleep(0.05)
        assert len(d.rec.of("sendChatAction")) == settled

    drive(controller, body)


def test_a_raise_while_starting_the_indicator_does_not_wedge_the_guard(
    controller, monkeypatch
) -> None:
    # The other half of the wedge hazard, and the one an `await`-shaped rule would miss: the danger
    # is RAISING, not awaiting. Everything between _ACTIVE.set() and the wrapper's try must be
    # empty, because an ordinary Exception from a non-awaiting statement there leaves the flag set
    # just as surely as a cancellation would — and _ACTIVE is process-lifetime (see the sibling test
    # below), so that is every later action silently losing its indicator, with a green suite.
    # Starting the ticker is the statement in question, so make its creation blow up.
    _fast_forward(monkeypatch)
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]
    real_indicate = typing_indicator._indicate

    def exploding_indicate(bot, chat_id):  # raises during argument evaluation, before create_task
        raise RuntimeError("simulated failure starting the indicator")

    monkeypatch.setattr(typing_indicator, "_indicate", exploding_indicate)

    async def body(d) -> None:
        await d.message("Envs")  # update 1: the wrapper raises before the handler runs at all
        assert "Something went wrong" in d.rec.of("sendMessage")[-1]["text"]

        monkeypatch.setattr(typing_indicator, "_indicate", real_indicate)
        _slow_controller(controller, "list_environments")
        await d.message("Envs")  # update 2 — a fresh, slow operator action

        assert d.rec.of("sendChatAction"), "the guard stayed set and disabled the indicator"

    drive(controller, body)


def test_a_cancelled_action_does_not_wedge_the_re_entrancy_guard(controller, monkeypatch) -> None:
    # _ACTIVE is NOT per-update-scoped: with concurrent_updates unset PTB awaits every update inline
    # in one long-lived fetcher task, so they share a single contextvars.Context and the flag is
    # narrowed to one action solely by the wrapper's `finally`. If a BaseException could escape past
    # that reset, the flag would stay set for the life of the process and every later action would
    # silently take the re-entrancy pass-through and get no indicator at all. Cancellation is the
    # BaseException that can reach a handler, so drive one straight through a live action.
    _fast_forward(monkeypatch)
    controller.list_result = [make_env("e-1", status=EnvStatus.running)]

    async def body(d) -> None:
        async def cancel_mid_flight(endpoint: str, payload: dict) -> None:
            raise asyncio.CancelledError

        d.rec.on_request = cancel_mid_flight
        with contextlib.suppress(asyncio.CancelledError):
            await d.message("Envs")  # update 1 dies inside a Telegram round-trip

        d.rec.on_request = None
        _slow_controller(controller, "list_environments")
        await d.message("Envs")  # update 2 — a fresh, slow operator action

        assert d.rec.of("sendChatAction"), "the guard stayed set and disabled the indicator"

    drive(controller, body)


# --- the clients screen (187): list, and revoke behind a confirm -------------------------


def _clients_token(d) -> str:
    """The generation token the last-rendered clients list addressed its rows with — read off the
    first ``cld:`` button. It is a random per-render value (D146 form 3), so a test reads what the
    render actually minted rather than reconstructing it."""
    for data in d.rec.last_callback_data():
        verb, _, rest = data.partition(":")
        if verb == render.CB_CLIENT:
            return rest.partition(":")[0]
    raise AssertionError(f"no clients-list row in {d.rec.last_callback_data()}")


def test_the_clients_screen_lists_every_named_client(controller) -> None:  # 187 V08
    # The clients screen lists BOTH halves — the chart-provisioned static clients and the
    # store-minted ones — each row saying which it is and opening its detail.
    controller.clients = [
        make_client("bot", source=ClientSource.static),
        make_client("vscode-laptop"),
    ]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        assert ("list_clients",) in controller.calls
        assert d.rec.last_button_text()[:2] == ["bot · static", "vscode-laptop · minted"]

    drive(controller, body)


def test_client_row_opens_its_detail_with_no_second_fetch(controller) -> None:  # 187 V08
    # The detail is render-only: the client is the stashed row itself (name and source both), so
    # opening it makes no controller call — surface ① has no per-client GET to make.
    controller.clients = [make_client("vscode-laptop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        await d.tap(cb2(render.CB_CLIENT, token, "0"), message_id=80)
        assert [c for c in controller.calls if c[0] == "list_clients"] == [("list_clients",)]
        assert "vscode-laptop" in d.rec.last_text()
        assert cb2(render.CB_CLIENT_REVOKE, token, "0") in d.rec.last_callback_data()

    drive(controller, body)


def test_client_detail_back_returns_to_a_freshly_fetched_list(controller) -> None:  # 187 V08
    # The screen's one navigation control — the list's Refresh and the « Back on both arms of a
    # client's detail carry the same bodyless verb — re-fetches and re-renders the list, so the
    # operator leaves a detail by the only exit it has and sees the set as it now stands.
    controller.clients = [make_client("laptop"), make_client("desktop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        await d.tap(cb2(render.CB_CLIENT, token, "0"), message_id=80)
        assert cb(render.CB_CLIENTS) in d.rec.last_callback_data()  # the detail's « Back
        controller.clients = [make_client("laptop")]  # revoked from elsewhere meanwhile
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        assert [c for c in controller.calls if c[0] == "list_clients"] == [("list_clients",)] * 2
        assert d.rec.last_button_text()[:1] == ["laptop · minted"]  # the re-fetched list

    drive(controller, body)


def test_client_revoke_confirms_first_then_revokes_and_relists(controller) -> None:  # 187 V08/V26
    # The two-verb confirm pair: the trigger renders the dialog and calls nothing; the affirmative
    # revokes the client by name and lands the operator back on a freshly fetched list, from which
    # the revoked client is gone.
    controller.clients = [make_client("vscode-laptop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        await d.tap(cb2(render.CB_CLIENT_REVOKE, token, "0"), message_id=80)
        assert "Revoke the credential for <b>vscode-laptop</b>?" in d.rec.last_text()
        assert not any(c[0] == "revoke_client" for c in controller.calls)  # confirm only
        controller.clients = []  # the store no longer holds it
        await d.tap(cb2(render.CB_CLIENT_REVOKE_OK, token, "0"), message_id=80)
        assert ("revoke_client", "vscode-laptop") in controller.calls
        assert "No clients" in d.rec.last_text()  # the re-fetched list, not the confirm

    drive(controller, body)


def test_client_revoke_resolves_the_stash_not_a_fresh_reorder(controller) -> None:  # D146
    # The stash captures the list the operator SAW: whatever a fresh GET would now put at that row
    # — a credential minted or revoked elsewhere reorders it — the index still resolves to the
    # client the operator tapped, so the revoke hits the right name.
    controller.clients = [make_client("laptop"), make_client("desktop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        controller.clients = [make_client("desktop"), make_client("laptop")]  # moved under it
        await d.tap(cb2(render.CB_CLIENT_REVOKE_OK, token, "0"), message_id=80)
        assert ("revoke_client", "laptop") in controller.calls
        assert not any(c == ("revoke_client", "desktop") for c in controller.calls)

    drive(controller, body)


def test_client_superseded_generation_recovers_never_acts(controller) -> None:  # D146 form 3
    # Each list render replaces the stash wholesale, so a confirm left on screen under an older
    # generation MISSES rather than resolving its index against the newer list — the hazard the
    # per-render token exists to close, since a name absent from the newer list would otherwise be
    # revoked in place of one that is.
    controller.clients = [make_client("laptop"), make_client("desktop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        stale = _clients_token(d)
        controller.clients = [make_client("desktop")]
        await d.tap(cb(render.CB_CLIENTS), message_id=80)  # a newer generation supersedes it
        await d.tap(cb2(render.CB_CLIENT_REVOKE_OK, stale, "0"), message_id=80)
        assert not any(c[0] == "revoke_client" for c in controller.calls)
        assert "expired" in d.rec.last_text().lower()

    drive(controller, body)


def test_client_negative_index_never_wraps_around(controller) -> None:  # D146 bounds check
    # A negative index is never emitted by a real button, but Python wraps it to the LAST element —
    # so an out-of-band "-1" would revoke the last client in the list. The explicit bounds check
    # degrades instead.
    controller.clients = [make_client("laptop"), make_client("desktop")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        await d.tap(cb2(render.CB_CLIENT_REVOKE_OK, token, "-1"), message_id=80)
        assert not any(c[0] == "revoke_client" for c in controller.calls)
        assert "expired" in d.rec.last_text().lower()

    drive(controller, body)


def test_client_revoke_refusal_renders_inline(controller) -> None:  # TD-07 / 187 V26
    # A record already gone (404 — revoked from another chat, or replaced by a re-enrolment) is a
    # refusal, not a silent success: the screen the operator tapped re-renders under it.
    controller.clients = [make_client("vscode-laptop")]
    controller.raise_on["revoke_client"] = client_gone_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        await d.tap(cb2(render.CB_CLIENT_REVOKE_OK, token, "0"), message_id=80)
        assert "No such client" in d.rec.last_text()

    drive(controller, body)


def test_the_clients_screen_refusal_renders_inline(controller) -> None:  # TD-07 / V25
    controller.raise_on["list_clients"] = controller_down_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        assert d.rec.held()[80].text == _bannered(
            render.refusal(controller_down_error().problem), render.home().text
        )

    drive(controller, body)


# --- client enrollment (187): answering the broadcast prompt ------------------------------

_REQUEST_ID = "Jx7q2fL0aQ9vBn3wRt8sYz"


def test_enrollment_approve_calls_the_route_and_terminates_the_prompt(controller) -> None:  # V11
    # The prompt is answered with NOTHING in chat_data: the request id rides the callback_data
    # inline (form 1), which is what lets a prompt sent before a bot restart still be answered
    # after one. The tapped alert becomes a button-less terminal, so it cannot be answered twice.
    async def body(d) -> None:
        await _tap_alert(d, cb(render.CB_ENROLL_OK, _REQUEST_ID))
        assert controller.calls == [("approve_enrollment", _REQUEST_ID)]
        edits = d.rec.of("editMessageText")
        assert [(p["chat_id"], p["message_id"]) for p in edits] == [(ALERT_CHAT_ID, 90)]
        assert "Enrollment approved" in d.rec.last_text()
        assert d.rec.last_callback_data() == []

    drive(controller, body)


def test_enrollment_deny_calls_the_deny_route_and_mints_nothing(controller) -> None:  # V11
    async def body(d) -> None:
        await _tap_alert(d, cb(render.CB_ENROLL_NO, _REQUEST_ID))
        assert controller.calls == [("deny_enrollment", _REQUEST_ID)]
        assert "Enrollment denied" in d.rec.last_text()
        assert d.rec.last_callback_data() == []

    drive(controller, body)


def test_answering_a_request_the_controller_no_longer_holds_says_so(controller) -> None:  # V11
    # The prompt goes to every alerts chat, so a request answered once leaves live copies of its
    # prompt on screen. Tapping one of those — like tapping a request that expired — is a 404 the
    # client reports as unresolved: a terminal state the operator is TOLD about, never a silent
    # no-op and never a second credential.
    controller.resolved_enrollments = {_REQUEST_ID}

    async def body(d) -> None:
        await _tap_alert(d, cb(render.CB_ENROLL_OK, _REQUEST_ID))
        assert controller.calls == [("approve_enrollment", _REQUEST_ID)]
        assert "Enrollment closed" in d.rec.last_text()
        assert "already answered" in d.rec.last_text()
        assert d.rec.last_callback_data() == []

    drive(controller, body)


def test_a_second_answer_of_the_same_request_never_mints_again(controller) -> None:  # V11/V18
    # Two copies of the prompt, answered in turn: the first resolves, the second is told the
    # request is closed. The route is called both times — the controller is the one arbiter of
    # what is still pending — but only the first one resolves it.
    async def body(d) -> None:
        await _tap_alert(d, cb(render.CB_ENROLL_OK, _REQUEST_ID))
        assert "Enrollment approved" in d.rec.last_text()
        await d.tap(cb(render.CB_ENROLL_OK, _REQUEST_ID), message_id=81)  # the UI chat's old copy
        assert controller.calls == [("approve_enrollment", _REQUEST_ID)] * 2
        assert "Enrollment closed" in d.rec.last_text()
        assert d.rec.of("editMessageText")[-1]["message_id"] == 81

    drive(controller, body)


def test_an_enrollment_refusal_is_bannered_onto_the_alert_and_keeps_its_buttons(controller) -> None:
    # V30 — any answer error but the 404, here the controller unreachable, is edited into the alert
    # as a banner above its content: the code to compare stays on screen, and so do Approve and
    # Deny, so the operator retries from the alert itself.
    error = controller_down_error()
    controller.raise_on["approve_enrollment"] = error

    async def body(d) -> None:
        await d.events.handle_enrollment(make_enrollment(request_id=_REQUEST_ID))
        alert = d.rec.of("sendMessage")[-1]
        await _tap_alert(d, cb(render.CB_ENROLL_OK, _REQUEST_ID), on=alert)
        assert d.rec.of("sendMessage") == [alert]
        [edit] = d.rec.of("editMessageText")
        assert (edit["chat_id"], edit["message_id"]) == (ALERT_CHAT_ID, 90)
        assert edit["text"].startswith(f"<blockquote>{render.refusal(error.problem)}</blockquote>")
        assert "Controller unreachable" in edit["text"]
        assert render.without_banner(edit["text"]) == alert["text"]
        assert edit["reply_markup"] == alert["reply_markup"]  # Approve and Deny stay

        del controller.raise_on["approve_enrollment"]
        await _tap_alert(d, cb(render.CB_ENROLL_OK, _REQUEST_ID), on=edit)
        assert d.rec.last_text() == render.enrollment_approved().text

    drive(controller, body)


def test_an_internal_refusal_on_an_alert_hides_its_detail_in_the_banner(controller) -> None:
    # The `internal` type keeps its detail behind the generic retry line, banner or not.
    problem = Problem(type="internal", title="Internal error", status=500, detail="KeyError: 'x'")
    controller.raise_on["deny_enrollment"] = ControllerError(500, problem)

    async def body(d) -> None:
        await d.events.handle_enrollment(make_enrollment(request_id=_REQUEST_ID))
        alert = d.rec.of("sendMessage")[-1]
        await _tap_alert(d, cb(render.CB_ENROLL_NO, _REQUEST_ID), on=alert)
        text = d.rec.last_text()
        assert "Internal error" in text
        assert "KeyError" not in text
        assert "try again" in text

    drive(controller, body)


def test_a_refused_alert_telegram_sends_without_content_is_left_as_it_is(controller) -> None:
    # A callback on a message Telegram deems too old carries no content, so there is nothing to set
    # the banner above: the alert is left as it is, its buttons still there to retry, and nothing
    # is sent in its place.
    controller.raise_on["cleanup_repo"] = repo_cleanup_conflict_error()

    async def body(d) -> None:
        chat = Chat(id=ALERT_CHAT_ID, type="group")
        query = CallbackQuery(
            id="q-old",
            from_user=User(id=CHAT_ID, is_bot=False, first_name="op"),
            chat_instance="ci",
            data=cb(render.CB_CLEANUP, "e-1"),
            message=InaccessibleMessage(chat=chat, message_id=90),
        )
        query.set_bot(d.app.bot)
        await d.app.process_update(Update(update_id=777001, callback_query=query))
        assert ("cleanup_repo", "e-1") in controller.calls
        assert len(d.rec.answers) == 1
        assert d.rec.sends == []

    drive(controller, body)


def test_an_enrollment_frame_alerts_the_prompt_to_every_alerts_chat(controller) -> None:  # V21
    # The prompt is an unsolicited, UNTRACKED alert: every alerts chat gets its own copy, loud, and
    # none of them is adopted as an env card — the frame names no env, so there is nothing for a
    # later state frame to edit into this message.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        sends = d.rec.of("sendMessage")
        assert sorted(p["chat_id"] for p in sends) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])
        assert all("Approve" in str(p["reply_markup"]) for p in sends)
        assert not any(p.get("disable_notification") for p in sends)
        assert d.live() is None

    drive(controller, body, settings=settings)


def test_an_enrollment_request_is_announced_once_per_request_id(controller) -> None:  # 241 §4.1
    # The controller re-announces every still-pending request on each connect; the bot posts a
    # request id's prompt once for the life of the process. Another request is its own prompt.
    async def body(d) -> None:
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        assert len(d.rec.of("sendMessage")) == 1
        await d.events.handle_enrollment(make_enrollment("vscode-desk", request_id="other-request"))
        assert len(d.rec.of("sendMessage")) == 2

    drive(controller, body)


@pytest.mark.parametrize("failing", [ALERT_CHAT_ID, OTHER_CHAT_ID])
def test_an_enrollment_prompt_counts_as_announced_once_it_reached_any_alerts_chat(
    controller, failing
) -> None:  # 241 §4.1
    # One alerts chat failing does not make the prompt unannounced: one copy reached the operator.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    def reject_one(endpoint: str, payload: dict) -> bool:
        return endpoint == "sendMessage" and payload["chat_id"] == failing

    rec = RecordingRequest(bad_request=reject_one)

    async def body(d) -> None:
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        await d.events.handle_enrollment(make_enrollment("vscode-laptop"))
        sent_to = [p["chat_id"] for p in d.rec.of("sendMessage")]
        assert sorted(sent_to) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])  # each chat once

    drive(controller, body, settings=settings, rec=rec)


# --- 228: the timer channel's skip / failure broadcast -----------------------------------------


def _named_fleet() -> list[Environment]:
    return [make_env("e-1", name="KubeCoder-1"), make_env("e-2", name="KubeCoder-2")]


def test_an_observed_in_use_skip_broadcasts_loud_with_its_judged_lines(controller) -> None:  # V03
    # The D2 ruling's shape, off a timer the bot holds: title · repo, the reason in words, and each
    # judged environment by the name the operator sees, with the controller's own detail. Every
    # alerts chat gets a fresh copy, loud, and none is adopted as an env card.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer())
        failure = timer_failure(
            judged=[("e-1", "session claude-2 is working"), ("e-2", "its setup is still running")]
        )
        await d.timer_frame(make_timer(last_failure=failure))
        sends = d.rec.of("sendMessage")
        assert sorted(p["chat_id"] for p in sends) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])
        for p in sends:
            assert p["text"] == (
                "⏭ Timer skipped: Nightly triage · KubeCoderApp/KubeCoder — every environment was"
                " in use:\n• KubeCoder-1: session claude-2 is working\n"
                "• KubeCoder-2: its setup is still running"
            )
            assert not p.get("disable_notification")  # LOUD: falsy-or-absent
            assert "reply_markup" not in p
        assert d.live() is None  # untracked

    drive(controller, body, settings=settings)


def test_an_observed_failure_names_the_environment_it_reached(controller) -> None:  # V12
    # A timeout states no minutes (plan review r1 Q1): nothing on the record bounds the run timeout.
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer())
        failure = timer_failure(TimerFailureReason.timeout, env_id="e-1")
        await d.timer_frame(make_timer(last_failure=failure))
        sends = d.rec.of("sendMessage")
        assert [p["text"] for p in sends] == [
            "❌ Timer failed: Nightly triage · KubeCoderApp/KubeCoder — timed out in KubeCoder-1"
        ]
        assert not sends[0].get("disable_notification")

    drive(controller, body)


def test_an_environment_the_bot_does_not_hold_is_named_by_its_env_id(controller) -> None:  # V03
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer())
        failure = timer_failure(
            TimerFailureReason.no_capacity,
            judged=[("e-1", "not running (stopped)"), ("e-9", "not running (stopped)")],
        )
        await d.timer_frame(make_timer(last_failure=failure))
        assert d.rec.last_text() == (
            "⏭ Timer skipped: Nightly triage · KubeCoderApp/KubeCoder — no capacity to start an"
            " environment:\n• KubeCoder-1: not running (stopped)\n• e-9: not running (stopped)"
        )

    drive(controller, body)


def test_a_success_a_run_starting_and_a_redelivery_broadcast_nothing(controller) -> None:  # V13
    # Open question 3's ruling: a finished run is not announced, nor is a run starting; and a frame
    # that leaves `lastFailure` as the bot holds it ended no failed run.
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        failure = timer_failure()
        await d.timer_frame(make_timer(last_failure=failure))
        running = TimerRunning(
            scheduled_for=failure.ended_at, started_at=failure.ended_at, started_environment=False
        )
        started = make_timer(last_failure=failure).model_copy(update={"running": running})
        await d.timer_frame(started)
        await d.timer_frame(make_timer(last_failure=failure, last_success=timer_success()))
        await d.timer_frame(make_timer(last_failure=failure, last_success=timer_success()))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_an_observed_forced_stop_broadcasts_the_sessions_it_ended(controller) -> None:  # 240 V07
    # Ruling D2's message, loud, to every alerts chat, naming the environment as the operator sees
    # it; untracked like the failure alert.
    settings = make_settings(alert_chat_ids=frozenset({ALERT_CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer())
        await d.timer_frame(make_timer(last_forced_stop=timer_forced_stop(["claude", "claude-2"])))
        sends = d.rec.of("sendMessage")
        assert sorted(p["chat_id"] for p in sends) == sorted([ALERT_CHAT_ID, OTHER_CHAT_ID])
        for p in sends:
            assert p["text"] == (
                "⏰ Nightly triage: stopped KubeCoder-1 after its run. It was started on an"
                " overflow slot, which is always freed when the run ends. Sessions ended: claude,"
                " claude-2."
            )
            assert not p.get("disable_notification")
            assert "reply_markup" not in p
        assert d.live() is None

    drive(controller, body, settings=settings)


def test_a_forced_stop_ending_no_other_session_or_first_seen_broadcasts_nothing(
    controller,
) -> None:  # 240 V07 / V09
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer(last_forced_stop=timer_forced_stop(["claude"])))
        await d.timer_frame(make_timer(last_forced_stop=timer_forced_stop([], env_id="e-2")))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_first_seen_timer_and_a_re_seed_broadcast_nothing(controller) -> None:  # V13 / V21
    # A timer the bot first learns of carries runs that ended before it was reading (D225), and a
    # (re)connect's seed makes every timer a first sighting again.
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer(last_failure=timer_failure()))
        await d.seed(*_named_fleet())
        failure = timer_failure(TimerFailureReason.controller_error)
        await d.timer_frame(make_timer(last_failure=failure))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


# --- 255: a one-off's retries alert once, as it enters the error state (Ruling D2) --------------


def _cycle_failure(hour: int, reason: TimerFailureReason = TimerFailureReason.in_use):
    return timer_failure(reason, ended_at=datetime(2026, 9, 19, hour, 0, tzinfo=UTC))


def test_a_one_off_whose_four_runs_fail_alerts_once_as_it_enters_the_error_state(
    controller,
) -> None:  # 255 V05
    # Each failure a retry still follows sends nothing; the fourth sends the one alert, loud, and
    # says the retries are used up. A run now that then fails alerts as any failure does.
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_one_off())
        for failed_runs in (1, 2, 3):
            ended = 2 * failed_runs
            retry_at = datetime(2026, 9, 19, ended + 1, 0, tzinfo=UTC)
            await d.timer_frame(
                make_one_off(
                    failed_runs=failed_runs, retry_at=retry_at, last_failure=_cycle_failure(ended)
                )
            )
            # the retry's run starts: the retry is consumed and the count stays
            await d.timer_frame(
                make_one_off(
                    failed_runs=failed_runs,
                    running=timer_running(),
                    last_failure=_cycle_failure(ended),
                )
            )
        assert d.rec.of("sendMessage") == []
        fourth = _cycle_failure(8, TimerFailureReason.timeout).model_copy(update={"env_id": "e-1"})
        await d.timer_frame(make_one_off(failed_runs=4, last_failure=fourth))
        sends = d.rec.of("sendMessage")
        assert [p["text"] for p in sends] == [
            "❌ Timer failed: Nightly triage · KubeCoderApp/KubeCoder — timed out in KubeCoder-1\n"
            "Its retries are used up: it runs again only on Run now."
        ]
        assert not sends[0].get("disable_notification")
        # a run now in the error state that fails: an alert as today, the retries line gone
        again = _cycle_failure(10, TimerFailureReason.turn_error)
        await d.timer_frame(make_one_off(failed_runs=4, last_failure=again))
        assert [p["text"] for p in d.rec.of("sendMessage")][1:] == [
            "❌ Timer failed: Nightly triage · KubeCoderApp/KubeCoder — the turn ended in an error"
        ]

    drive(controller, body)


def test_a_one_off_failure_outside_its_retries_alerts_as_today(controller) -> None:  # 255 V05
    # A run now that fails begins no retries: no retry follows, so the failure is announced.
    async def body(d) -> None:
        await d.seed(*_named_fleet())
        await d.timer_frame(make_one_off())
        await d.timer_frame(make_one_off(last_failure=_cycle_failure(2)))
        assert [p["text"] for p in d.rec.of("sendMessage")] == [
            "⏭ Timer skipped: Nightly triage · KubeCoderApp/KubeCoder — every environment was in"
            " use"
        ]

    drive(controller, body)


def test_a_timer_gone_for_a_timer_not_held_renders_nothing(controller) -> None:  # V13
    async def body(d) -> None:
        await d.timer_gone_frame("never-held")
        assert d.rec.of("sendMessage") == []
        assert d.rec.of("editMessageText") == []

    drive(controller, body)


# --- 228: the Timers screens — list, detail, Delete and Run now --------------------------------

_TIMERS_MSG = 50
_A = "a1a1a1a1"
_B = "b2b2b2b2"
_SOONER = datetime(2026, 9, 18, 23, 0, tzinfo=UTC)


def _timers_token(payload: dict) -> str:
    """The generation token a Timers-list render addressed its rows with (D146 form 3) — read off
    the first row, since it is minted per render."""
    for data in _callback_data(payload):
        verb, _, rest = data.partition(":")
        if verb == render.CB_TIMER:
            return rest.partition(":")[0]
    raise AssertionError(f"no Timers row in {_callback_data(payload)}")


def _screen(d, message_id: int = _TIMERS_MSG) -> dict:
    """What ``message_id`` shows now: its last edit."""
    return _edits_on(d, message_id)[-1]


def _rows(payload: dict) -> list[str]:
    """A Timers list's row labels, without the « Back."""
    return [b["text"] for b in RecordingRequest.buttons_of(payload) if b["text"] != "« Back"]


async def _open_timers(d, *timers, message_id: int = _TIMERS_MSG) -> str:
    """Seed the named fleet, push ``timers`` as the stream would, and open the Timers list from
    Home's button on ``message_id``; answers the list's generation token."""
    await d.seed(*_named_fleet())
    for timer in timers:
        await d.timer_frame(timer)
    await d.tap(cb(render.CB_MENU, "tmr"), message_id=message_id)
    return _timers_token(_screen(d, message_id))


def test_home_timers_opens_every_projects_timers_by_next_run(controller) -> None:  # V06 / V15
    # A global surface: every project's timers, soonest first, each row its title, repo and next
    # run — and nothing listed from the controller: the rows are what the stream pushed.
    async def body(d) -> None:
        await d.message("Home")
        await d.seed(*_named_fleet())
        await d.timer_frame(make_timer(_A))
        await d.timer_frame(
            make_timer(_B, title="Weekly", repo="pvginkel/Other", next_run_at=_SOONER)
        )
        calls = list(controller.calls)
        await d.tap(cb(render.CB_MENU, "tmr"), message_id=FIRST_VIEW)
        assert controller.calls == calls
        listing = _screen(d, FIRST_VIEW)
        assert listing["text"] == "<b>Timers</b> (2)"
        rows = _rows(listing)
        assert rows[0].startswith("🕒 Weekly · pvginkel/Other · ")
        assert rows[1].startswith("🕒 Nightly triage · KubeCoderApp/KubeCoder · ")
        assert _callback_data(listing)[-1] == cb(render.CB_MENU, "home")
        assert len(d.rec.of("sendMessage")) == 1  # Home: the list is an edit

    drive(controller, body)


def test_a_timer_row_opens_its_detail_naming_its_environments(controller) -> None:  # V06 / V08
    failure = timer_failure(judged=[("e-1", "session claude-2 is working")])

    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A, last_failure=failure))
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=_TIMERS_MSG)
        detail = _screen(d)
        assert detail["text"].startswith("<b>Nightly triage</b> · KubeCoderApp/KubeCoder\n")
        assert "• KubeCoder-1: session claude-2 is working" in detail["text"]
        assert "<blockquote>Triage the open issues.</blockquote>" in detail["text"]
        assert _callback_data(detail) == [
            cb2(render.CB_TIMER_RUN, token, "0"),
            cb2(render.CB_TIMER_DELETE, token, "0"),
            cb(render.CB_MENU, "tmr"),
        ]
        # the detail's « Back is the list again
        await d.tap(cb(render.CB_MENU, "tmr"), message_id=_TIMERS_MSG)
        assert _screen(d)["text"] == "<b>Timers</b> (1)"

    drive(controller, body)


def test_delete_confirms_first_then_deletes_the_timer_the_operator_saw(controller) -> None:  # V06
    # The session-stop shape: the trigger renders the confirm and calls nothing; the affirmative
    # deletes the exact timer and lands on the list, which the timer leaves with its timer-gone.
    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A), make_timer(_B, next_run_at=_SOONER))
        await d.tap(cb2(render.CB_TIMER, token, "1"), message_id=_TIMERS_MSG)
        await d.tap(cb2(render.CB_TIMER_DELETE, token, "1"), message_id=_TIMERS_MSG)
        assert not any(c[0] == "delete_timer" for c in controller.calls)
        assert _screen(d)["text"].startswith("Delete timer <b>Nightly triage</b>")
        await d.tap(cb2(render.CB_TIMER_DELETE_OK, token, "1"), message_id=_TIMERS_MSG)
        assert ("delete_timer", _A) in controller.calls
        assert _screen(d)["text"] == "<b>Timers</b> (2)"
        await d.timer_gone_frame(_A)
        assert _screen(d)["text"] == "<b>Timers</b> (1)"

    drive(controller, body)


def test_a_refused_delete_re_renders_the_confirm_under_the_banner(controller) -> None:  # V06/V25
    controller.raise_on["delete_timer"] = controller_down_error()

    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A))
        await d.tap(cb2(render.CB_TIMER_DELETE, token, "0"), message_id=_TIMERS_MSG)
        confirm = _screen(d)
        await d.tap(cb2(render.CB_TIMER_DELETE_OK, token, "0"), message_id=_TIMERS_MSG)
        shown = _screen(d)
        assert shown["text"] == _bannered(
            render.refusal(controller_down_error().problem), confirm["text"]
        )
        assert shown["reply_markup"] == confirm["reply_markup"]
        assert d.live() == Live(_TIMERS_MSG, TimersView(TimerScreen.confirm, _A, token, "0"))
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_run_now_runs_the_timer_and_its_frames_move_the_detail(controller) -> None:  # V06 / V15
    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A))
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=_TIMERS_MSG)
        edits = len(_edits_on(d, _TIMERS_MSG))
        await d.tap(cb2(render.CB_TIMER_RUN, token, "0"), message_id=_TIMERS_MSG)
        assert ("run_timer", _A) in controller.calls
        assert len(_edits_on(d, _TIMERS_MSG)) == edits  # the detail is left to the channel
        await d.timer_frame(make_timer(_A, running=timer_running("e-1")))
        detail = _screen(d)
        assert "⏳ Running since " in detail["text"] and " in KubeCoder-1\n" in detail["text"]
        assert _callback_data(detail)[0] == cb2(render.CB_TIMER_RUN, token, "0")

    drive(controller, body)


def test_run_now_while_a_run_is_in_flight_is_the_refusal(controller) -> None:  # V06 / V25
    controller.raise_on["run_timer"] = timer_in_flight_error(_A)

    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A, running=timer_running()))
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=_TIMERS_MSG)
        detail = _screen(d)
        await d.tap(cb2(render.CB_TIMER_RUN, token, "0"), message_id=_TIMERS_MSG)
        shown = _screen(d)
        assert shown["text"].startswith(
            f"<blockquote><b>timer &#x27;{_A}&#x27; has a run in flight</b>"
        )
        assert shown["text"] == _bannered(
            render.refusal(timer_in_flight_error(_A).problem), detail["text"]
        )
        assert shown["reply_markup"] == detail["reply_markup"]
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_the_screens_follow_a_one_offs_retries_into_the_error_state(controller) -> None:  # 255 V09
    # The list's row and the open detail re-render as the frames land: the pending retry with its
    # number and time, then the error state, Run now and Delete beside it throughout.
    retry_at = datetime(2026, 9, 19, 7, 0, tzinfo=UTC)
    skipped = timer_failure(ended_at=datetime(2026, 9, 19, 6, 0, tzinfo=UTC))
    failed = timer_failure(TimerFailureReason.timeout, ended_at=retry_at)

    async def body(d) -> None:
        token = await _open_timers(d, make_one_off(_A))
        await d.timer_frame(
            make_one_off(_A, failed_runs=3, retry_at=retry_at, last_failure=skipped)
        )
        [row] = _rows(_screen(d))
        assert row.startswith("⏭ Nightly triage · KubeCoderApp/KubeCoder · retry 3 at ")
        token = _timers_token(_screen(d))
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=_TIMERS_MSG)
        assert "\nNext run: retry 3 at " in _screen(d)["text"]
        await d.timer_frame(make_one_off(_A, failed_runs=4, last_failure=failed))
        detail = _screen(d)
        assert (
            "\n⛔ In error. Its retries are used up: it runs again only on Run now.\n"
            in (detail["text"])
        )
        assert _callback_data(detail) == [
            cb2(render.CB_TIMER_RUN, token, "0"),
            cb2(render.CB_TIMER_DELETE, token, "0"),
            cb(render.CB_MENU, "tmr"),
        ]
        await d.tap(cb(render.CB_MENU, "tmr"), message_id=_TIMERS_MSG)
        assert _rows(_screen(d)) == ["⛔ Nightly triage · KubeCoderApp/KubeCoder · in error"]

    drive(controller, body)


def test_the_list_follows_the_timer_channel_in_place(controller) -> None:  # V15
    # No Refresh and no poll: a timer created, a run ending and a timer deleted each re-render the
    # list a chat is showing, by edit.
    async def body(d) -> None:
        await _open_timers(d, make_timer(_A))
        assert "Refresh" not in _rows(_screen(d))
        await d.timer_frame(make_timer(_B, title="Weekly", next_run_at=_SOONER))
        assert _screen(d)["text"] == "<b>Timers</b> (2)"
        await d.timer_frame(make_timer(_A, last_failure=timer_failure()))
        assert any(row.startswith("⏭ Nightly triage") for row in _rows(_screen(d)))
        await d.timer_gone_frame(_B)
        assert _screen(d)["text"] == "<b>Timers</b> (1)"
        # the one fresh message is the skip broadcast; every screen change was an edit
        assert [p["text"][:16] for p in d.rec.of("sendMessage")] == ["⏭ Timer skipped:"]

    drive(controller, body)


def test_a_frame_moves_only_its_own_timers_detail(controller) -> None:  # V15
    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A), make_timer(_B, next_run_at=_SOONER))
        await d.tap(cb2(render.CB_TIMER, token, "1"), message_id=_TIMERS_MSG)  # _A's detail
        edits = len(_edits_on(d, _TIMERS_MSG))
        await d.timer_frame(make_timer(_B, next_run_at=_SOONER, last_success=timer_success()))
        assert len(_edits_on(d, _TIMERS_MSG)) == edits
        await d.timer_frame(make_timer(_A, last_success=timer_success("e-2")))
        assert "Last success: " in _screen(d)["text"]
        assert " in KubeCoder-2\n" in _screen(d)["text"]

    drive(controller, body)


@pytest.mark.parametrize(
    "opened", [[], [render.CB_TIMER], [render.CB_TIMER, render.CB_TIMER_DELETE]]
)
def test_a_departed_timer_leaves_the_list_and_the_screens_showing_it(controller, opened) -> None:
    # V15 / 241 §3.5: a detail or confirm whose timer is gone backs out to the list it no longer
    # appears in; the list itself just loses the row.
    async def body(d) -> None:
        weekly = make_timer(_B, title="Weekly", next_run_at=_SOONER)
        token = await _open_timers(d, make_timer(_A), weekly)
        for verb in opened:
            await d.tap(cb2(verb, token, "1"), message_id=_TIMERS_MSG)  # row 1 = _A
        await d.timer_gone_frame(_A)
        screen = _screen(d)
        assert screen["text"] == "<b>Timers</b> (1)"
        assert [row.split(" · ")[0] for row in _rows(screen)] == ["🕒 Weekly"]
        assert d.live() == Live(_TIMERS_MSG, TimersView(TimerScreen.listing))
        # the retired screen is the list now, and follows the channel as one
        await d.timer_frame(make_timer(_A))
        assert _screen(d)["text"] == "<b>Timers</b> (2)"

    drive(controller, body)


def test_a_reseed_drops_a_timer_deleted_while_the_stream_was_down(controller) -> None:  # V21
    # The seed carries no end marker: the (re)connect empties the list a chat is showing and each
    # seed frame refills it, so a timer whose frame never comes is gone from it — silently.
    async def body(d) -> None:
        await _open_timers(d, make_timer(_A), make_timer(_B, next_run_at=_SOONER))
        await d.seed(*_named_fleet())
        assert _screen(d)["text"] == "<b>No timers</b>\nNo project has a timer."
        await d.timer_frame(make_timer(_B, title="Weekly", next_run_at=_SOONER))
        assert _screen(d)["text"] == "<b>Timers</b> (1)"
        assert _rows(_screen(d))[0].startswith("🕒 Weekly · ")
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_row_tapped_after_its_list_reordered_acts_on_nothing(controller) -> None:  # D146
    # A frame that reorders the rows re-stashes them under a new generation: a tap still carrying
    # the old one lands on the list as it now stands instead of resolving its index against the new
    # order — and the new generation resolves.
    async def body(d) -> None:
        old = await _open_timers(d, make_timer(_A))
        await d.timer_frame(make_timer(_B, next_run_at=_SOONER))
        new = _timers_token(_screen(d))
        assert new != old
        await d.tap(cb2(render.CB_TIMER_DELETE_OK, old, "0"), message_id=_TIMERS_MSG)
        assert not any(c[0] == "delete_timer" for c in controller.calls)
        assert _screen(d)["text"] == "<b>Timers</b> (2)"
        await d.tap(cb2(render.CB_TIMER_DELETE_OK, new, "0"), message_id=_TIMERS_MSG)
        assert ("delete_timer", _B) in controller.calls

    drive(controller, body)


@pytest.mark.parametrize("verb", [render.CB_TIMER_RUN, render.CB_TIMER_DELETE_OK])
def test_an_address_that_misses_acts_on_nothing(controller, verb) -> None:  # D146
    # A restart drops chat_data, and a negative index never wraps to the last row.
    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A))
        await d.tap(cb2(verb, "deadbeef", "0"), message_id=_TIMERS_MSG)
        await d.tap(cb2(verb, token, "-1"), message_id=_TIMERS_MSG)
        assert not any(c[0] in ("run_timer", "delete_timer") for c in controller.calls)
        assert _screen(d)["text"] == "<b>Timers</b> (1)"

    drive(controller, body)


def test_home_releases_the_screen_it_replaces(controller) -> None:  # V15
    # The hub is a view no frame repaints: backing out to it from the Timers list or the env list
    # leaves nothing behind to repaint that list back over it.
    async def body(d) -> None:
        await _open_timers(d, make_timer(_A))
        await d.tap(cb(render.CB_MENU, "home"), message_id=_TIMERS_MSG)
        await d.tap(cb(render.CB_MENU, "ls"), message_id=60)
        await d.tap(cb(render.CB_MENU, "home"), message_id=60)
        edits = len(d.rec.of("editMessageText"))
        await d.timer_frame(make_timer(_A, last_success=timer_success()))
        await d.state_frame(make_env("e-1", name="KubeCoder-1", status=EnvStatus.stopped))
        assert len(d.rec.of("editMessageText")) == edits

    drive(controller, body)


# --- slice 229 R5: the active list by default, the stopped environments behind "Stopped" ------

_LIVE = make_env("e-live", status=EnvStatus.running)
_PARKED = make_env("e-parked", status=EnvStatus.stopped)
_TO_ACTIVE = cb(render.CB_MENU, "ls")
_TO_STOPPED = cb(render.CB_MENU, "stopped")


def _data(payload: dict) -> list[str]:
    return [
        b["callback_data"] for b in RecordingRequest.buttons_of(payload) if "callback_data" in b
    ]


def _back(payload: dict) -> str:
    """Where the payload's « Back goes."""
    (back,) = [
        b["callback_data"] for b in RecordingRequest.buttons_of(payload) if b["text"] == "« Back"
    ]
    return back


def test_every_way_into_the_list_opens_the_active_list(controller) -> None:  # 229 V12
    controller.list_result = [_LIVE, _PARKED]

    async def body(d) -> None:
        await d.message("Envs")
        await d.message("Envs")  # the action bar
        await d.tap(_TO_ACTIVE, message_id=60)  # the Home hub's Environments
        lists = [p for p in d.rec.of("sendMessage") if not RecordingRequest.reply_keyboard(p)]
        for shown in [*lists, _edits_on(d, 60)[-1]]:
            assert "<b>Environments</b> (1)" in shown["text"]
            assert _data(shown) == [
                cb(render.CB_ENV, "e-live"),
                cb(render.CB_MENU, "create"),
                _TO_STOPPED,
                cb(render.CB_MENU, "home"),
            ]

    drive(controller, body)


def test_stopped_shows_the_rest_and_back_returns(controller) -> None:  # 229 V11
    controller.list_result = [_LIVE, _PARKED]

    async def body(d) -> None:
        await d.message("Envs")
        await d.tap(_TO_STOPPED, message_id=FIRST_VIEW)
        shown = _edits_on(d, FIRST_VIEW)[-1]
        assert shown["text"] == "<b>Stopped environments</b> (1)"
        assert _data(shown) == [cb(render.CB_ENV_STOPPED, "e-parked"), _TO_ACTIVE]
        await d.tap(_TO_ACTIVE, message_id=FIRST_VIEW)
        assert _edits_on(d, FIRST_VIEW)[-1]["text"] == "<b>Environments</b> (1)"

    drive(controller, body)


def test_an_env_that_stops_moves_to_the_stopped_list_by_itself(controller) -> None:  # 229 V12
    # Each chat's list refreshes as the list it is showing, so the env leaves one and joins the
    # other with no operator action.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(_LIVE, _PARKED)
        await d.message("Envs")
        await d.message("Envs", chat_id=OTHER_CHAT_ID)
        other_list = FIRST_VIEW + 1  # the other chat's list, sent next
        await d.tap(_TO_STOPPED, message_id=other_list, chat_id=OTHER_CHAT_ID)

        await d.state_frame(make_env("e-live", status=EnvStatus.stopped))

        active = _edits_on(d, FIRST_VIEW)[-1]
        assert active["text"] == "No active environments."
        assert _data(active) == [
            cb(render.CB_MENU, "create"),
            _TO_STOPPED,
            cb(render.CB_MENU, "home"),
        ]
        stopped = _edits_on(d, other_list)[-1]
        assert stopped["text"] == "<b>Stopped environments</b> (2)"
        assert cb(render.CB_ENV_STOPPED, "e-live") in _data(stopped)

        await d.state_frame(make_env("e-live", status=EnvStatus.starting))  # …and back again
        assert "<b>Environments</b> (1)" in _edits_on(d, FIRST_VIEW)[-1]["text"]
        assert "(1)" in _edits_on(d, other_list)[-1]["text"]

    drive(controller, body, settings=settings)


def test_a_card_opened_from_the_stopped_list_backs_out_to_it(controller) -> None:  # 229 V15
    # Through the card's confirm dialogs, its actions, its live refreshes and its session screens,
    # the card's « Back keeps going to the list the card was opened from.
    controller.list_result = [_LIVE, _PARKED]
    controller.by_id = {"e-parked": _PARKED}

    async def body(d) -> None:
        card = FIRST_VIEW
        await d.message("Envs")
        await d.tap(_TO_STOPPED, message_id=card)
        await d.tap(cb(render.CB_ENV_STOPPED, "e-parked"), message_id=card)
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED

        for verb in (
            render.CB_DELETE,
            render.CB_RESET,
            render.CB_SESSIONS,
            render.CB_SESSIONS_HEADLESS,
        ):
            await d.tap(cb(verb, "e-parked"), message_id=card)
            await d.tap(cb(render.CB_ENV, "e-parked"), message_id=card)
            assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED, verb
        await d.tap(cb(render.CB_RENAME, "e-parked"), message_id=card)
        await d.tap(cb(render.CB_ENV, "e-parked"), message_id=card)  # the prompt's « Back
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED

        await d.tap(cb(render.CB_START, "e-parked"), message_id=card)  # an action re-rendering it
        assert "Starting" in _edits_on(d, card)[-1]["text"]
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED
        await d.state_frame(make_env("e-parked", status=EnvStatus.running))  # a live refresh
        assert "Running" in _edits_on(d, card)[-1]["text"]
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED

        await d.tap(_TO_STOPPED, message_id=card)
        assert _edits_on(d, card)[-1]["text"] == "<b>Stopped environments</b> (1)"

    drive(controller, body)


def test_a_renamed_card_keeps_the_list_its_card_came_from(controller) -> None:  # 229 V15
    # A typed rename sends the card fresh below the name: the new message takes over the origin
    # the prompt's card held, and so does the Clear tap's in-place card.
    controller.by_id = {"e-parked": _PARKED}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV_STOPPED, "e-parked"), message_id=80)
        await d.tap(cb(render.CB_RENAME, "e-parked"), message_id=80)
        await d.message("Parked")
        card = SENT_MESSAGE_ID  # below the name
        assert _back(d.rec.of("sendMessage")[-1]) == _TO_STOPPED
        await d.state_frame(make_env("e-parked", name="Parked", status=EnvStatus.stopped))
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED

        await d.tap(cb(render.CB_RENAME, "e-parked"), message_id=card)
        await d.tap(cb(render.CB_RENAME_CLEAR, "e-parked"), message_id=card)
        assert "<b>e-parked</b>" in _edits_on(d, card)[-1]["text"]
        assert _back(_edits_on(d, card)[-1]) == _TO_STOPPED

    drive(controller, body)


def test_each_chat_s_card_backs_out_to_the_list_it_came_from(controller) -> None:  # 229 V15
    # One env, two cards: a state frame renders each with its own « Back.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))
    controller.by_id = {"e-parked": _PARKED}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV_STOPPED, "e-parked"), message_id=80)
        await d.tap(cb(render.CB_ENV, "e-parked"), message_id=90, chat_id=OTHER_CHAT_ID)
        await d.state_frame(make_env("e-parked", status=EnvStatus.starting))
        assert _back(_edits_on(d, 80)[-1]) == _TO_STOPPED
        assert _back(_edits_on(d, 90)[-1]) == _TO_ACTIVE

    drive(controller, body, settings=settings)


def test_a_card_opened_from_no_list_backs_out_to_the_active_list(controller) -> None:  # 229 V15
    controller.by_id = {"e-parked": _PARKED}

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-parked"), message_id=60)  # a card no list opened
        assert _back(_edits_on(d, 60)[-1]) == _TO_ACTIVE
        await d.state_frame(_PARKED)  # and a live refresh keeps it
        assert _back(_edits_on(d, 60)[-1]) == _TO_ACTIVE

    drive(controller, body)


def test_a_card_deleted_under_its_confirm_backs_out_to_its_list(controller) -> None:  # 229 V15
    # The env was already gone when the confirmed delete landed: the confirm backs out onto the
    # list the card came from (241 §3.5).
    controller.by_id = {"e-parked": _PARKED}
    controller.list_result = [_LIVE]

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV_STOPPED, "e-parked"), message_id=80)
        await d.tap(cb(render.CB_DELETE, "e-parked"), message_id=80)
        await d.tap(cb(render.CB_DELETE_OK, "e-parked"), message_id=80)
        landed = _edits_on(d, 80)[-1]
        assert landed["text"] == render.env_list([_LIVE], view=EnvList.stopped).text
        assert d.live() == Live(80, EnvListView(EnvList.stopped))

    drive(controller, body)


# --- 241 §3.4 / §3.5: one live message per UI chat, and pushes that only repaint it ----------


def test_a_tap_makes_the_tapped_message_live(controller) -> None:  # V19 / V01
    # A tap edits the tapped message and makes it the chat's live one: the next frame repaints it,
    # never the message that was live before.
    controller.by_id = {"e-1": make_env("e-1")}
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        assert d.live() == Live(80, _card("e-1"))
        await d.tap(cb(render.CB_MENU, "ls"), message_id=90)  # an older message, tapped
        assert d.live() == Live(90, EnvListView(EnvList.active))

        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))

        assert d.rec.of("editMessageText")[-1]["message_id"] == 90
        assert len(_edits_on(d, 80)) == 1  # the card the operator left stands as it was
        assert d.rec.of("sendMessage") == []

    drive(controller, body)


def test_a_fresh_send_becomes_live(controller) -> None:  # V19
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.message("Envs")
        assert d.live() == Live(FIRST_VIEW, EnvListView(EnvList.active))
        await d.message("Home")
        assert d.live() == Live(FIRST_VIEW + 1, HOME)
        assert [p["message_id"] for p in d.rec.of("deleteMessage")] == [FIRST_VIEW]

    drive(controller, body)


@pytest.mark.parametrize(
    ("tap", "view"),
    [
        (cb(render.CB_MENU, "home"), HOME),
        (cb(render.CB_MENU, "cap"), CAPACITY),
        (cb(render.CB_CLIENTS), ClientsView(ClientScreen.listing)),
        (cb(render.CB_MENU, "create"), CreateView),
    ],
)
def test_home_capacity_clients_and_the_create_flow_follow_no_frames(controller, tap, view) -> None:
    # V21: none of them is repainted by any frame kind, the one env they might name included.
    controller.capacity_view = _capacity_view()
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.tap(tap, message_id=80)
        shown = d.live().view
        assert shown == view or (view is CreateView and isinstance(shown, CreateView))
        edits_before = len(d.rec.of("editMessageText"))

        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        await d.sessions_frame("e-1", [make_session("claude")])
        await d.timer_frame(make_timer())
        await d.gone_frame("e-1")

        assert len(d.rec.of("editMessageText")) == edits_before
        assert d.rec.of("sendMessage") == []
        assert d.live() == Live(80, shown)

    drive(controller, body)


def test_each_ui_chat_repaints_its_own_live_message(controller) -> None:  # V19
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        _card_on(d, 55, "e-1")
        _list_on(d, 66, chat_id=OTHER_CHAT_ID)

        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))

        edits = {(p["chat_id"], p["message_id"]): p["text"] for p in d.rec.of("editMessageText")}
        assert set(edits) == {(CHAT_ID, 55), (OTHER_CHAT_ID, 66)}
        assert "Stopping" in edits[(CHAT_ID, 55)]  # the card…
        assert _LIST_HEADER in edits[(OTHER_CHAT_ID, 66)]  # …and the list, each in its own chat
        assert d.rec.of("sendMessage") == []

    drive(controller, body, settings=settings)


def test_an_alert_tap_in_a_chat_with_both_roles_leaves_the_live_message(controller) -> None:
    # V31: the alert's own button edits that alert only; it never becomes the live message, so the
    # next frame still repaints the card, not the alert.
    controller.cleanup_returns = _cleaned_env()

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.starting))
        _card_on(d, 77, "e-1")
        await _open_issues(d)  # the alert lands in the same chat, below the card
        alert_id = d.rec.of("sendMessage")[-1]
        assert alert_id["chat_id"] == CHAT_ID
        alert = SENT_MESSAGE_ID  # the test's one fresh send
        await d.tap(cb(render.CB_CLEANUP, "e-1"), message_id=alert)

        assert _edits_on(d, alert)  # the alert took the outcome…
        assert d.live() == Live(77, _card("e-1"))  # …and the card stayed live
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        assert d.rec.of("editMessageText")[-1]["message_id"] == 77

    drive(controller, body, settings=make_settings(**_BOTH_ROLES))


def test_frames_for_one_view_collapse_into_one_write_of_the_latest(controller) -> None:  # V20
    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        _card_on(d, 55, "e-1")

        for status in (EnvStatus.stopping, EnvStatus.stopped, EnvStatus.starting):
            await d.events.handle_state(make_env("e-1", status=status))
        await d.settle()

        assert [p["message_id"] for p in d.rec.of("editMessageText")] == [55]
        assert render._STATUS_WORD[EnvStatus.starting] in d.rec.last_text()  # the latest wins

    drive(controller, body)


def test_the_stream_writes_a_live_message_at_most_once_a_second(controller) -> None:  # V20
    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        _card_on(d, 55, "e-1")

        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        assert d.clock.sleeps == []  # the first repaint is not held back
        written_at = d.clock.now
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))

        assert d.clock.sleeps == [events.REPAINT_INTERVAL_SECONDS]  # the second waited its turn
        assert d.clock.now - written_at == events.REPAINT_INTERVAL_SECONDS
        assert [p["message_id"] for p in d.rec.of("editMessageText")] == [55, 55]
        assert "Stopped" in d.rec.last_text()

    drive(controller, body)


def test_a_deferred_repaint_holds_up_no_frame_no_other_chat_and_no_alert(controller) -> None:
    # V19: chat A was just repainted, so its next repaint waits; meanwhile the frames after it are
    # dispatched, chat B is repainted at once, and the alert the frame fires is sent.
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.seed(make_env("e-1"), make_env("e-2"))
        _card_on(d, 55, "e-1")
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))  # chat A just written
        _card_on(d, 66, "e-2", chat_id=OTHER_CHAT_ID)
        d.clock.gate = asyncio.Event()

        await d.events.handle_state(make_env("e-1", status=EnvStatus.error))  # alerts
        await d.events.handle_state(make_env("e-2", status=EnvStatus.stopping))
        for _ in range(5):
            await asyncio.sleep(0)

        assert [p["chat_id"] for p in d.rec.of("sendMessage")] == [ALERT_CHAT_ID]
        assert "Stopping" in _edits_on(d, 66)[-1]["text"]  # chat B: at once
        assert "Error" not in _edits_on(d, 55)[-1]["text"]  # chat A: still waiting
        d.clock.gate.set()
        await d.settle()
        assert "Error" in _edits_on(d, 55)[-1]["text"]

    drive(controller, body, settings=settings)


def test_a_tap_is_answered_at_once_and_no_repaint_lands_an_older_view(controller) -> None:
    # V20: a repaint deferred from before the tap renders what the bot held then — the env as
    # stopped. The operator's Start is answered at once, from the controller, and that deferred
    # repaint must not land the older card over it afterwards.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}

    async def body(d) -> None:
        await d.seed(make_env("e-1", status=EnvStatus.stopped))
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.state_frame(make_env("e-1", status=EnvStatus.stopped))  # a repaint just landed
        d.clock.gate = asyncio.Event()
        await d.events.handle_state(make_env("e-1", status=EnvStatus.stopped))  # deferred
        await asyncio.sleep(0)

        await d.tap(cb(render.CB_START, "e-1"), message_id=80)
        assert "Starting" in _edits_on(d, 80)[-1]["text"]  # answered at once
        edits_after_tap = len(_edits_on(d, 80))
        d.clock.gate.set()
        await d.settle()

        assert len(_edits_on(d, 80)) == edits_after_tap  # the older card never landed
        assert "Starting" in _edits_on(d, 80)[-1]["text"]

    drive(controller, body)


@pytest.mark.parametrize("verb", [render.CB_SESSIONS, render.CB_SESSIONS_HEADLESS])
def test_a_tap_inside_the_repaint_window_keeps_the_departed_envs_back_out(
    controller, verb
) -> None:  # V05, V20
    # The env left while its repaint was deferred, and the tap renders its session list from the
    # set the departure dropped: that write shows no departure, so the repaint backs it out.
    controller.by_id = {"e-1": make_env("e-1")}

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))  # a repaint just landed
        d.clock.gate = asyncio.Event()
        await d.events.handle_gone("e-1")  # deferred
        await asyncio.sleep(0)

        await d.tap(cb(verb, "e-1"), message_id=80)
        d.clock.gate.set()
        await d.settle()

        assert d.live() == Live(80, EnvListView(EnvList.active))
        assert _edits_on(d, 80)[-1]["text"] == "No active environments."

    drive(controller, body)


def test_a_tap_inside_the_repaint_window_keeps_the_ended_sessions_back_out(controller) -> None:
    # V05, V20: the detail renders from the row the list stashed, not from the held set the frame
    # already moved, so its write shows nothing of the session ending and the repaint backs it out.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        both = [make_session("alpha"), make_session("beta")]
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", both)
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        await d.sessions_frame("e-1", both)  # a repaint just landed
        d.clock.gate = asyncio.Event()
        await d.events.handle_sessions(
            EnvironmentSessions(env_id="e-1", sessions=[make_session("beta")])
        )  # "alpha" ended; deferred
        await asyncio.sleep(0)

        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)  # alpha's row
        d.clock.gate.set()
        await d.settle()

        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.sessions))
        assert _edits_on(d, 80)[-1]["text"] == "<b>Sessions</b> (1)"

    drive(controller, body)


# --- 241 §3.5: a session's screens back out once it has left the set --------------------


def _session_detail_on_80(d, name: str, *, headless: bool = False):
    """Open ``name``'s detail on message 80 through the screens the operator taps."""
    tok = render.envtok("e-1")
    held = d.session_sets.sessions("e-1")
    mode = SessionMode.headless if headless else SessionMode.interactive
    index = [s.name for s in held if s.mode is mode].index(name)
    ref = f"h{index}" if headless else str(index)
    return [
        cb(render.CB_SESSIONS_HEADLESS if headless else render.CB_SESSIONS, "e-1"),
        cb2(render.CB_SESSION, tok, ref),
    ]


@pytest.mark.parametrize("confirm", [False, True])
def test_a_session_screen_backs_out_to_its_list_once_the_session_left_the_set(
    controller, confirm
) -> None:  # V05
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", [make_session("alpha"), make_session("beta")])
        for data in _session_detail_on_80(d, "alpha"):
            await d.tap(data, message_id=80)
        if confirm:
            await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)
        edits_before = len(_edits_on(d, 80))

        await d.sessions_frame("e-1", [make_session("alpha"), make_session("gamma")])
        assert len(_edits_on(d, 80)) == edits_before  # its session is still there: it stands

        await d.sessions_frame("e-1", [make_session("beta")])  # "alpha" ended

        landed = _edits_on(d, 80)[-1]
        assert landed["text"] == "<b>Sessions</b> (1)"
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.sessions))
        # and the backed-out list re-stashed the rows it shows
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=80)
        assert "beta" in d.rec.last_text()

    drive(controller, body)


def test_a_stop_in_flight_across_its_screens_back_out_acts_on_nothing(controller) -> None:
    # D146: the back-out re-stashes the slot the confirm's controls index, so a Yes tapped as it
    # landed would resolve row 0 into the list now in its place — "beta". It stops nothing.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", [make_session("alpha"), make_session("beta")])
        for data in _session_detail_on_80(d, "alpha"):
            await d.tap(data, message_id=80)
        await d.tap(cb2(render.CB_SESSION_STOP, tok, "0"), message_id=80)
        await d.sessions_frame("e-1", [make_session("beta")])  # "alpha" ended; backed out

        await d.tap(cb2(render.CB_SESSION_STOP_OK, tok, "0"), message_id=80)  # the Yes in flight

        assert not any(call[0] == "stop_session" for call in controller.calls)
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.sessions))

    drive(controller, body)


def test_a_headless_session_stands_on_a_set_the_bot_cannot_tell_from_a_restore_set(
    controller,
) -> None:  # V22
    # With no worker status the controller sends the set the env's next boot restores, which holds
    # no headless row whether or not the session ended; the env projection is what says so, its
    # worker-derived fields null. A headless detail stands on such a set.
    async def body(d) -> None:
        await d.seed(make_env("e-1"))  # no setup, setupRunning false: no worker status
        await d.sessions_frame("e-1", [make_session("claude"), _headless("agent")])
        for data in _session_detail_on_80(d, "agent", headless=True):
            await d.tap(data, message_id=80)
        edits_before = len(_edits_on(d, 80))

        await d.sessions_frame("e-1", [make_session("claude")])

        assert len(_edits_on(d, 80)) == edits_before
        assert d.live().view.screen is EnvScreen.session

    drive(controller, body)


@pytest.mark.parametrize(
    ("env", "pushed"),
    [
        # the projection carries worker status, so the set is the live one
        (failed_setup_env("e-1"), [make_session("claude")]),
        (make_env("e-1", setup_running=True), [make_session("claude")]),
        # a set holding a headless row is never a restore set
        (make_env("e-1"), [make_session("claude"), _headless("agent-2")]),
    ],
)
def test_a_headless_session_backs_out_on_its_envs_live_set(controller, env, pushed) -> None:
    # V22
    async def body(d) -> None:
        await d.seed(env)
        await d.sessions_frame("e-1", [make_session("claude"), _headless("agent")])
        for data in _session_detail_on_80(d, "agent", headless=True):
            await d.tap(data, message_id=80)

        await d.sessions_frame("e-1", pushed)

        assert _edits_on(d, 80)[-1]["text"].startswith("<b>Headless</b> (")
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.headless))

    drive(controller, body)


def test_a_session_screen_stands_until_a_set_has_reached_its_env(controller) -> None:  # V22
    # A gone the env's next state frame contradicts — a projection that faulted for one reconcile —
    # drops the env's set; the set it held is pending a repaint with it. Within one repaint the env
    # stands, so nothing departs, and no set has reached it since: the session is not taken for
    # gone on the empty answer the bot gives for an env it holds no set for.
    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.sessions_frame("e-1", [make_session("alpha")])
        for data in _session_detail_on_80(d, "alpha"):
            await d.tap(data, message_id=80)
        edits_before = len(_edits_on(d, 80))

        await d.events.handle_sessions(
            EnvironmentSessions(env_id="e-1", sessions=[make_session("alpha")])
        )
        await d.events.handle_gone("e-1")
        await d.events.handle_state(make_env("e-1"))
        await d.settle()

        assert len(_edits_on(d, 80)) == edits_before
        assert d.live().view.screen is EnvScreen.session
        await d.sessions_frame("e-1", [])  # a set arrives, and it is without "alpha"
        assert d.live() == Live(80, EnvView("e-1", EnvList.active, EnvScreen.sessions))

    drive(controller, body)


def test_run_now_makes_the_tapped_detail_live_without_a_write(controller) -> None:  # V18 / V19
    # The detail sits on a message older than the live one (a delete the bot could not make): the
    # tap makes it live without a write, and the live message it replaces is deleted.
    deletable = {"yes": False}
    rec = RecordingRequest(
        bad_request=lambda endpoint, _: endpoint == "deleteMessage" and not deletable["yes"]
    )

    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A))
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=_TIMERS_MSG)
        await d.message("Home")  # another message is live now
        home = d.live().message_id
        edits = len(_edits_on(d, _TIMERS_MSG))
        deletable["yes"] = True

        await d.tap(cb2(render.CB_TIMER_RUN, token, "0"), message_id=_TIMERS_MSG)

        assert len(_edits_on(d, _TIMERS_MSG)) == edits  # the tap renders nothing…
        assert d.live() == Live(_TIMERS_MSG, TimersView(TimerScreen.detail, _A, token, "0"))
        assert d.rec.of("deleteMessage")[-1]["message_id"] == home
        assert home not in d.rec.held()
        await d.timer_frame(make_timer(_A, running=timer_running("e-1")))
        assert "⏳ Running since " in d.rec.held()[_TIMERS_MSG].text  # …and it follows the frames

    drive(controller, body, rec=rec)


def test_the_deleted_line_is_gone() -> None:  # 241 §3.9 / V05
    assert not hasattr(render, "deleted")
    for module in (events, handlers, render):
        assert "<b>Deleted</b>" not in inspect.getsource(module)


# --- 241 §3.4 / §3.6: the chat kept to one message ----------------------------------------


def _deleted(d) -> list[int]:
    """The message ids the bot asked Telegram to delete, in order."""
    return [p["message_id"] for p in d.rec.of("deleteMessage")]


def test_a_keyboard_press_is_answered_below_and_the_live_message_it_replaces_is_deleted(
    controller,
) -> None:  # V01 / V19
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.message("Envs")
        [listing] = d.rec.of("sendMessage")
        assert listing["disable_notification"] is True
        assert _deleted(d) == [80]
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))

    drive(controller, body)


def test_the_bot_deletes_only_messages_it_sent(controller) -> None:  # V06
    # Whatever the operator sends — a keyboard press, typed text, a command, a sticker — stays:
    # every id the bot deletes is one it sent or wrote.
    controller.list_result = [make_env("e-1")]
    controller.recents = [repo_item("a/b")]
    controller.capacity_view = _capacity_view()

    async def body(d) -> None:
        await d.message("/start")
        await d.message("Envs")
        await d.message("hello")
        await d.photo()
        await d.message("/frobnicate")
        await d.message("Create")
        await d.message("Home")
        await d.tap(cb(render.CB_MENU, "cap"), message_id=d.live().message_id)
        sent = set(range(SENT_MESSAGE_ID, SENT_MESSAGE_ID + len(d.rec.of("sendMessage"))))
        written = sent | {p["message_id"] for p in d.rec.of("editMessageText")}
        assert not any("Something went wrong" in p["text"] for p in d.rec.sends)
        assert len(_deleted(d)) >= 6
        assert set(_deleted(d)) <= written
        assert SENT_MESSAGE_ID not in _deleted(d)  # the carrier /start sent
        assert list(d.rec.held()) == [SENT_MESSAGE_ID, d.live().message_id]

    drive(controller, body)


def test_a_tap_on_a_message_that_is_not_live_makes_it_live_and_deletes_the_live_one(
    controller,
) -> None:  # V19
    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)  # the live one: nothing to delete
        assert _deleted(d) == []
        await d.tap(cb(render.CB_MENU, "home"), message_id=70)  # an older message, scrolled back
        assert _deleted(d) == [80]
        assert d.rec.of("sendMessage") == []
        assert d.live() == Live(70, HOME)

    drive(controller, body)


def test_an_edit_of_a_message_gone_falls_back_to_a_fresh_send(controller) -> None:  # V19
    # The operator deleted the message by hand while a tap on it was in flight: the view lands
    # fresh, silent, below, and is live; its rows resolve against the message they landed on.
    async def body(d) -> None:
        tok = render.envtok("e-1")
        await d.sessions_frame("e-1", [make_session("alpha")])
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.app.bot.delete_message(CHAT_ID, 80)  # by hand

        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)

        [listing] = d.rec.of("sendMessage")
        assert "alpha" in str(listing["reply_markup"])
        assert listing["disable_notification"] is True
        assert RecordingRequest.reply_keyboard(listing) is None
        assert d.live() == Live(SENT_MESSAGE_ID, EnvView("e-1", EnvList.active, EnvScreen.sessions))
        await d.tap(cb2(render.CB_SESSION, tok, "0"), message_id=SENT_MESSAGE_ID)
        assert "alpha" in d.rec.held()[SENT_MESSAGE_ID].text
        assert not any("Something went wrong" in p["text"] for p in d.rec.sends)

    drive(controller, body)


@pytest.mark.parametrize("refusal", ["Message to delete not found", "Message can't be deleted"])
def test_a_failed_delete_is_logged_and_ignored(controller, caplog, refusal: str) -> None:  # V19
    # The previous live message is gone already, or past Telegram's 48-hour delete limit: the view
    # still lands and is live, and nothing is said to the operator.
    from telegram.error import BadRequest

    class Refusing(RecordingRequest):
        async def do_request(self, url, method, request_data=None, **kwargs):
            if url.endswith("/deleteMessage"):
                self.calls.append(("deleteMessage", dict(request_data.parameters)))
                raise BadRequest(refusal)
            return await super().do_request(url, method, request_data, **kwargs)

    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        with caplog.at_level("INFO", logger="kubecoder_bot.messaging"):
            await d.message("Envs")
        assert _deleted(d) == [80]
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))
        assert [p["text"] for p in d.rec.of("sendMessage")] == [d.rec.held()[SENT_MESSAGE_ID].text]
        assert "could not delete message 80" in caplog.text

    drive(controller, body, rec=Refusing())


def test_the_live_message_never_carries_the_reply_keyboard(controller) -> None:  # V23 / 242 V09
    # The carrier /start sends is the one keyboard send, and it never becomes live: a fresh send
    # carries none, with or without a live message known, and the taps and repaints after /start
    # edit the view below the carrier, never the carrier itself.
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.message("Envs")  # no live message known
        await d.message("Home")  # one known
        await d.message("/start")
        carrier = FIRST_VIEW + 2
        await d.tap(cb(render.CB_MENU, "ls"), message_id=d.live().message_id)
        await d.state_frame(make_env("e-1", status=EnvStatus.stopping))
        keyboard_sends = [p for p in d.rec.of("sendMessage") if RecordingRequest.reply_keyboard(p)]
        assert keyboard_sends == [d.rec.of("sendMessage")[2]]
        assert keyboard_sends[0]["disable_notification"] is True
        edited = [p["message_id"] for p in d.rec.of("editMessageText")]
        assert len(edited) >= 2  # the tap, then the repaint
        assert set(edited) == {d.live().message_id}
        assert d.live().message_id != carrier
        assert [mid for mid, held in d.rec.held().items() if held.reply_keyboard] == [carrier]
        assert list(d.rec.held()) == [carrier, d.live().message_id]
        assert _deleted(d) == [FIRST_VIEW, FIRST_VIEW + 1]  # the env list, then Home, each replaced

    drive(controller, body)


def test_each_ui_chat_keeps_its_own_live_message(controller) -> None:  # V19
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.tap(cb(render.CB_MENU, "home"), message_id=90, chat_id=OTHER_CHAT_ID)
        await d.message("Home")
        assert d.rec.of("deleteMessage") == [{"chat_id": CHAT_ID, "message_id": 80}]
        assert d.live(OTHER_CHAT_ID) == Live(90, HOME)

    drive(controller, body, settings=settings)


def test_an_alert_in_a_chat_with_both_roles_is_never_deleted(controller) -> None:  # V31
    # The alert lands below the live message and stays; the next press brings the view back down
    # and deletes the live message it replaces, never the alert.
    settings = make_settings(alert_chat_ids=frozenset({CHAT_ID}))
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.seed(make_env("e-1"))
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)
        await d.notification_frame("e-1", "build done")
        [alert] = d.rec.of("sendMessage")
        assert not alert.get("disable_notification")  # loud
        assert d.live() == Live(80, HOME)  # the alert is not live
        await d.message("Envs")
        assert _deleted(d) == [80]
        assert SENT_MESSAGE_ID in d.rec.held()  # the alert stands
        assert d.live() == Live(SENT_MESSAGE_ID + 1, EnvListView(EnvList.active))

    drive(controller, body, settings=settings)


# --- 241 §3.1: the live view re-sent below what names no screen ---------------------------


async def _to_sessions(d, *taps: str) -> None:
    await d.sessions_frame(
        "e-1",
        [make_session("alpha"), make_session("bg", mode=SessionMode.headless)],
    )
    for data in (cb(render.CB_ENV, "e-1"), *taps):
        await d.tap(data, message_id=80)


_TOK = render.envtok("e-1")

# Each live view the operator can leave on screen, reached by taps on message 80, and a control
# of the re-sent copy that has to resolve on the message it now sits on (or None).
_RESENT_VIEWS = [
    pytest.param([cb(render.CB_MENU, "ls")], cb(render.CB_ENV, "e-1"), id="env-list"),
    pytest.param([cb(render.CB_MENU, "stopped")], None, id="stopped-list"),
    pytest.param([cb(render.CB_ENV_STOPPED, "e-1")], None, id="card"),
    *(
        pytest.param([cb(render.CB_ENV, "e-1"), cb(verb, "e-1")], cb(ok, "e-1"), id=verb)
        for verb, ok in [
            (render.CB_STOP, render.CB_STOP_OK),
            (render.CB_KILL, render.CB_KILL_OK),
            (render.CB_DELETE, render.CB_DELETE_OK),
            (render.CB_RESET, render.CB_RESET_OK),
            (render.CB_RESTART, render.CB_RESTART_OK),
        ]
    ),
    pytest.param("sessions", cb2(render.CB_SESSION, _TOK, "0"), id="sessions"),
    pytest.param("headless", cb2(render.CB_SESSION, _TOK, "h0"), id="headless"),
    pytest.param("detail", cb2(render.CB_SESSION_STOP, _TOK, "0"), id="session-detail"),
    pytest.param("stop", cb2(render.CB_SESSION_STOP_OK, _TOK, "0"), id="session-stop"),
    pytest.param("launch", cb2(render.CB_SESSION_CWD, _TOK, "1"), id="launch-picker"),
    pytest.param([cb(render.CB_MENU, "home")], None, id="home"),
    pytest.param([cb(render.CB_MENU, "cap")], None, id="capacity"),
    pytest.param([cb(render.CB_CLIENTS)], None, id="clients"),
    pytest.param("client", None, id="client-detail"),
    pytest.param("revoke", None, id="revoke-confirm"),
    pytest.param("timers", None, id="timers"),
    pytest.param("timer", None, id="timer-detail"),
    pytest.param("timer-delete", None, id="timer-delete"),
]


async def _reach(d, steps) -> None:
    """Leave the view ``steps`` names live on message 80."""
    if isinstance(steps, list):
        for data in steps:
            await d.tap(data, message_id=80)
        return
    if steps in ("sessions", "detail", "stop"):
        await _to_sessions(d, cb(render.CB_SESSIONS, "e-1"))
        if steps != "sessions":
            await d.tap(cb2(render.CB_SESSION, _TOK, "0"), message_id=80)
        if steps == "stop":
            await d.tap(cb2(render.CB_SESSION_STOP, _TOK, "0"), message_id=80)
    elif steps == "headless":
        await _to_sessions(d, cb(render.CB_SESSIONS_HEADLESS, "e-1"))
    elif steps == "launch":
        d.controller.cwds = ["KubeCoder", "Shared"]
        await _to_sessions(d, cb(render.CB_SESSIONS, "e-1"), cb(render.CB_SESSION_START, "e-1"))
    elif steps in ("client", "revoke"):
        await d.tap(cb(render.CB_CLIENTS), message_id=80)
        token = _clients_token(d)
        verb = render.CB_CLIENT if steps == "client" else render.CB_CLIENT_REVOKE
        await d.tap(cb2(verb, token, "0"), message_id=80)
    else:
        token = await _open_timers(d, make_timer(_A), message_id=80)
        if steps != "timers":
            await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=80)
        if steps == "timer-delete":
            await d.tap(cb2(render.CB_TIMER_DELETE, token, "0"), message_id=80)


@pytest.mark.parametrize(("steps", "control"), _RESENT_VIEWS)
def test_every_live_view_re_sends_below_as_it_stood(controller, steps, control) -> None:  # V16
    env = make_env("e-1", status=EnvStatus.stopped)
    controller.by_id = {"e-1": env}
    controller.list_result = [env]
    controller.capacity_view = _capacity_view()
    controller.clients = [make_client("vscode-laptop")]
    controller.session_op = _op()

    async def body(d) -> None:
        await _reach(d, steps)
        shown, view = _edits_on(d, 80)[-1], d.live().view
        calls = len(controller.calls)

        await d.message("hello")

        [resent] = d.rec.of("sendMessage")
        assert resent["text"] == shown["text"]
        labels = [[b["text"] for b in RecordingRequest.buttons_of(p)] for p in (resent, shown)]
        assert labels[0] == labels[1]
        if steps != [cb(render.CB_CLIENTS)]:  # the clients list re-fetches: a new generation
            assert _callback_data(resent) == _callback_data(shown)
        assert resent["disable_notification"] is True
        assert _deleted(d) == [80]
        assert d.live() == Live(SENT_MESSAGE_ID, view)
        acted = [c for c in controller.calls[calls:] if c[0] not in _READS]
        assert acted == []  # a re-send only renders
        if control is not None:  # its controls resolve on the message they now sit on
            await d.tap(control, message_id=SENT_MESSAGE_ID)
            assert "expired" not in d.rec.held()[SENT_MESSAGE_ID].text
            assert not any("Something went wrong" in p["text"] for p in d.rec.sends)

    drive(controller, body)


def test_a_re_send_of_a_bannered_view_clears_the_banner(controller) -> None:  # V25
    # The banner clears on the next render: the live view re-sent below stray text is the view as
    # the bot rendered it, without the banner it was shown under.
    controller.list_result = [make_env("e-1")]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION, "deadbeef", "0"), message_id=80)  # a stash miss
        assert d.rec.held()[80].text.startswith(_bannered(render.view_expired(), ""))
        await d.message("hello")
        assert d.rec.held()[SENT_MESSAGE_ID].text == render.env_list([make_env("e-1")]).text
        assert d.live() == Live(SENT_MESSAGE_ID, EnvListView(EnvList.active))

    drive(controller, body)


_READS = {
    "list_environments",
    "get_environment",
    "capacity",
    "list_clients",
    "recent_repos",
    "list_session_cwds",
}


def test_a_re_sent_stash_slot_leaves_the_old_message_resolving_nothing(controller) -> None:
    # The old message's rows were moved with it: on a copy the bot could not delete, a row misses
    # and recovers rather than resolving against the list now on the new message.
    rec = RecordingRequest(bad_request=lambda endpoint, _: endpoint == "deleteMessage")

    async def body(d) -> None:
        await _to_sessions(d, cb(render.CB_SESSIONS, "e-1"))
        await d.message("hello")
        await d.tap(cb2(render.CB_SESSION, _TOK, "0"), message_id=80)
        assert "expired" in d.rec.held()[80].text

    drive(controller, body, rec=rec)


def test_a_re_sent_timers_list_and_detail_keep_their_rows(controller) -> None:  # V16 / D146
    # The Timers screens address rows through the message's own slot: re-sent, the list's rows open
    # their detail, and the detail's controls act on the timer it shows.
    async def body(d) -> None:
        token = await _open_timers(d, make_timer(_A), message_id=80)
        await d.message("hello")
        listing = d.live().message_id
        await d.tap(cb2(render.CB_TIMER, token, "0"), message_id=listing)
        assert d.live() == Live(listing, TimersView(TimerScreen.detail, _A, token, "0"))

        await d.message("hello")
        detail = d.live().message_id
        assert detail != listing
        await d.tap(cb2(render.CB_TIMER_RUN, token, "0"), message_id=detail)
        assert ("run_timer", _A) in controller.calls

    drive(controller, body)


# --- 241 §3.7: refusals and errors as a banner -------------------------------------------------


def test_the_typed_input_bookkeeping_is_gone() -> None:  # 241 §3.9 / V27
    for name in (
        "searching_placeholder",
        "renaming_placeholder",
        "rename_not_applied",
        "workflow_interrupted",
    ):
        assert not hasattr(render, name), name
    assert not hasattr(handlers, "workflow_abandon_message")
    assert not hasattr(handlers, "_retire_prompt")
    for module in (handlers, render):
        source = inspect.getsource(module)
        assert "Rename not applied" not in source
        assert "Something else arrived" not in source
        assert "has expired — open Envs" not in source


def test_a_refused_tap_on_a_message_that_is_not_live_banners_what_it_shows(controller) -> None:
    # V25 — a tap on a message other than the live one acted from what that message shows, which
    # Telegram hands back with the tap: it is edited under the refusal, its buttons kept, and the
    # live message — whose view the bot knows — is left as it is.
    error = admission_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}
    controller.raise_on["start_environment"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        old_card = dict(d.rec.held()[80].payload, message_id=70)
        await d.tap(cb(render.CB_MENU, "home"), message_id=80)  # 80 now shows Home
        await d.tap(cb(render.CB_START, "e-1"), message_id=70, on=old_card)

        shown = d.rec.held()[70].payload
        assert shown["text"] == _bannered(render.refusal(error.problem), old_card["text"])
        assert shown["reply_markup"] == old_card["reply_markup"]
        assert d.live() == Live(80, HOME)
        assert _deleted(d) == []

    drive(controller, body)


def test_a_repeated_refusal_replaces_the_banner(controller) -> None:  # V25
    # The banner is no part of what the view records, so a second refusal swaps it rather than
    # stacking a second one above the first.
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}
    controller.raise_on["start_environment"] = admission_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        card = d.rec.held()[80].text
        await d.tap(cb(render.CB_START, "e-1"), message_id=80)
        controller.raise_on["start_environment"] = controller_down_error()
        await d.tap(cb(render.CB_START, "e-1"), message_id=80)
        assert d.rec.held()[80].text == _bannered(
            render.refusal(controller_down_error().problem), card
        )

    drive(controller, body)


def test_an_internal_refusal_hides_its_detail_behind_the_retry_line(controller) -> None:  # V25
    problem = Problem(
        type="internal", title="Internal error", status=500, detail="KeyError('pod') in reconcile"
    )
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}
    controller.raise_on["start_environment"] = ControllerError(500, problem)

    async def body(d) -> None:
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.tap(cb(render.CB_START, "e-1"), message_id=80)
        text = d.rec.held()[80].text
        assert text.startswith("<blockquote><b>Internal error</b>\nThat action didn't go through.")
        assert "KeyError" not in text

    drive(controller, body)


def test_a_refused_send_with_no_live_view_lands_on_home(controller) -> None:  # V25 / V23
    # With no live view known there is no view to re-render: Home renders under the banner, sent
    # alone as any fresh send with no live message known is.
    controller.raise_on["list_environments"] = controller_down_error()

    async def body(d) -> None:
        await d.message("Envs")
        [home] = d.rec.of("sendMessage")
        assert RecordingRequest.reply_keyboard(home) is None
        assert home["text"] == _bannered(
            render.refusal(controller_down_error().problem), render.home().text
        )
        assert list(d.rec.held()) == [FIRST_VIEW]
        assert d.live() == Live(FIRST_VIEW, HOME)

    drive(controller, body)


@pytest.mark.parametrize(
    "leave",
    [
        pytest.param(lambda d: d.message("Envs"), id="hub-label"),
        pytest.param(lambda d: d.message("Create"), id="create-re-entry"),
    ],
)
def test_a_refused_way_out_of_a_flow_lands_the_banner_on_home(controller, leave) -> None:  # V25
    # Leaving a flow ends it whether or not the screen it leads to renders; refused, the banner
    # cannot land on the flow's prompt, whose controls no longer answer, so it lands on Home.
    error = controller_down_error()
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}
    controller.raise_on["list_environments"] = error
    controller.raise_on["recent_repos"] = error

    async def body(d) -> None:
        await d.tap(cb(render.CB_RENAME, "e-1"), message_id=80)
        await leave(d)
        assert d.rec.held()[SENT_MESSAGE_ID].text == _bannered(
            render.refusal(error.problem), render.home().text
        )
        assert list(d.rec.held()) == [SENT_MESSAGE_ID]
        assert d.live() == Live(SENT_MESSAGE_ID, HOME)
        assert "rename_env" not in d.app.chat_data[CHAT_ID]
        await d.message("My Env")
        assert not any(c[0] == "rename_environment" for c in controller.calls)

    drive(controller, body)


def test_a_refused_way_out_of_a_create_lands_the_banner_on_home(controller) -> None:  # V25
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("Create")
        controller.raise_on["recent_repos"] = controller_down_error()
        await d.message("Create")  # re-entry, refused
        assert d.live().view == HOME
        assert d.rec.held()[d.live().message_id].text.startswith("<blockquote>")
        assert "candidates" not in d.app.chat_data[CHAT_ID]
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)

    drive(controller, body)


def test_a_refusal_inside_the_repaint_window_leaves_the_pending_repaint(controller) -> None:
    # V20 / V25 — the banner re-renders the card as the bot last wrote it, which a frame pending in
    # the repaint window has already moved past: the repaint still lands that frame, and clears the
    # banner as the next render does.
    stopped = make_env("e-1", status=EnvStatus.stopped)
    controller.by_id = {"e-1": stopped}
    controller.raise_on["start_environment"] = admission_error()

    async def body(d) -> None:
        await d.seed(stopped)
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)
        await d.state_frame(stopped)  # a repaint just landed
        d.clock.gate = asyncio.Event()
        moved = make_env("e-1", status=EnvStatus.stopped, name="Renamed elsewhere")
        await d.events.handle_state(moved)  # deferred
        await asyncio.sleep(0)

        await d.tap(cb(render.CB_START, "e-1"), message_id=80)
        assert d.rec.held()[80].text.startswith("<blockquote>")
        d.clock.gate.set()
        await d.settle()

        assert d.rec.held()[80].text == render.env_detail(moved).text

    drive(controller, body)


def test_an_unhandled_error_on_an_alert_tap_banners_that_alert(controller) -> None:  # V25 / V30
    # The last-resort banner goes onto the tapped alert, as a refusal there does — never into a
    # fresh message in the alerts chat.
    controller.raise_on["cleanup_repo"] = RuntimeError("a bug")

    async def body(d) -> None:
        await _open_issues(d)
        alert = d.rec.of("sendMessage")[-1]
        await _tap_alert(d, cb(render.CB_CLEANUP, "e-1"), on=alert)
        [edit] = d.rec.of("editMessageText")
        assert (edit["chat_id"], edit["message_id"]) == (ALERT_CHAT_ID, 90)
        assert edit["text"] == _bannered(render.something_went_wrong(), alert["text"])
        assert edit["reply_markup"] == alert["reply_markup"]
        assert d.rec.of("sendMessage") == [alert]

    drive(controller, body)


def test_an_unhandled_error_on_an_alert_telegram_sends_without_content_leaves_it(
    controller,
) -> None:
    # V25 / V30 — where on_error's alert branch parts from the generic banner: an alert whose
    # content Telegram withholds is left as it is, never edited into Home nor recorded live in the
    # alerts chat, and nothing is sent in its place.
    controller.raise_on["cleanup_repo"] = RuntimeError("a bug")

    async def body(d) -> None:
        chat = Chat(id=ALERT_CHAT_ID, type="group")
        query = CallbackQuery(
            id="q-old",
            from_user=User(id=CHAT_ID, is_bot=False, first_name="op"),
            chat_instance="ci",
            data=cb(render.CB_CLEANUP, "e-1"),
            message=InaccessibleMessage(chat=chat, message_id=90),
        )
        query.set_bot(d.app.bot)
        await d.app.process_update(Update(update_id=777002, callback_query=query))
        assert ("cleanup_repo", "e-1") in controller.calls
        assert d.rec.sends == []
        assert d.live(ALERT_CHAT_ID) is None

    drive(controller, body)
