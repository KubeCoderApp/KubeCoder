"""Dispatcher flow tests — the bot's acceptance criteria (slices/bot.md §AC).

Each test drives the dispatcher with a Telegram update (or a surface-② event) and asserts
on the fake Telegram client's recorded messages/buttons. No network, no controller.
"""

from __future__ import annotations

import asyncio

from kubecoder_bot import render
from kubecoder_bot.dispatcher import Dispatcher
from kubecoder_bot.render import cb
from kubecoder_bot.state import BotState
from kubecoder_contracts import EnvStatus, EventType, TunnelState, TunnelStatus

from .conftest import (
    CHAT_ID,
    OTHER_CHAT_ID,
    admission_error,
    callback_update,
    deleted_event,
    event,
    make_env,
    make_settings,
    message_update,
    ready_env,
    repo_item,
    scored,
)


def _dispatcher(telegram, controller, settings=None) -> Dispatcher:
    return Dispatcher(settings or make_settings(), telegram, controller, BotState())


def run(coro) -> None:
    asyncio.run(coro)


def _data(telegram) -> list[str]:
    return telegram.all_callback_data()


# --- AC6: authorisation -----------------------------------------------------------------


def test_idle_message_dumps_intro(telegram, controller) -> None:
    run(_dispatcher(telegram, controller).handle_update(message_update("hello")))
    assert "KubeCoder" in telegram.last_text()
    assert cb(render.CB_MENU, "create") in _data(telegram)


def test_group_message_ignored(telegram, controller) -> None:
    run(
        _dispatcher(telegram, controller).handle_update(
            message_update("/create", chat_type="group")
        )
    )
    assert telegram.sent == [] and telegram.edited == []


def test_non_allowlisted_chat_ignored(telegram, controller) -> None:
    run(
        _dispatcher(telegram, controller).handle_update(
            message_update("/create", chat_id=OTHER_CHAT_ID)
        )
    )
    assert telegram.sent == [] and telegram.edited == []


def test_callback_from_unauthorised_chat_ignored(telegram, controller) -> None:
    run(
        _dispatcher(telegram, controller).handle_update(
            callback_update("m:ls", chat_id=OTHER_CHAT_ID)
        )
    )
    assert telegram.answered == []  # not even acked
    assert telegram.sent == [] and telegram.edited == []


# --- AC1: menu UX -----------------------------------------------------------------------


def test_start_drops_create_workflow_and_shows_intro(telegram, controller) -> None:
    d = _dispatcher(telegram, controller)
    d.state.begin_create(CHAT_ID, [repo_item("a/b")])
    run(d.handle_update(message_update("/start")))
    assert d.state.is_awaiting_repo(CHAT_ID) is False
    assert "KubeCoder" in telegram.last_text()


def test_unknown_command_shows_intro(telegram, controller) -> None:
    run(_dispatcher(telegram, controller).handle_update(message_update("/frobnicate")))
    assert "KubeCoder" in telegram.last_text()


def test_bare_slash_shows_intro(telegram, controller) -> None:
    run(_dispatcher(telegram, controller).handle_update(message_update("/")))
    assert "KubeCoder" in telegram.last_text()


# --- AC2: create by click ---------------------------------------------------------------


def test_create_shows_recent_repos_as_buttons(telegram, controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]
    d = _dispatcher(telegram, controller)
    run(d.handle_update(message_update("/create")))
    assert ("recent_repos",) in controller.calls
    assert cb(render.CB_REPO, "0") in _data(telegram)
    assert d.state.is_awaiting_repo(CHAT_ID) is True


def test_pick_repo_creates_env_and_ready_event_updates_message(telegram, controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    d = _dispatcher(telegram, controller)
    run(d.handle_update(message_update("/create")))

    # tap the repo button (callback carries the message that held it)
    run(d.handle_update(callback_update(cb(render.CB_REPO, "0"), message_id=70)))
    assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
    assert "Creating" in telegram.last_text()
    assert d.state.is_awaiting_repo(CHAT_ID) is False  # workflow ended

    env = ready_env()
    run(d.handle_event(event(EventType.ready, env)))
    # the SAME message (id 70) is edited in place, now with links + a Tunnel button
    assert telegram.edited[-1][1] == 70
    assert "Ready" in telegram.last_text()
    assert f"{env.env_id}.home:5000" in telegram.last_text()
    assert cb(render.CB_TUNNEL, env.env_id) in _data(telegram)


# --- AC3: create by fuzzy type ----------------------------------------------------------


def test_typed_text_during_create_triggers_fuzzy_search(telegram, controller) -> None:
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]
    d = _dispatcher(telegram, controller)
    d.state.begin_create(CHAT_ID, [])  # in /create, awaiting a repo
    run(d.handle_update(message_update("desinassist")))
    assert ("search_repos", "desinassist") in controller.calls
    assert cb(render.CB_REPO, "0") in _data(telegram)
    assert "DesignAssistant" in telegram.last_text() or any(
        "DesignAssistant" in b.text for row in telegram.last_buttons() for b in row
    )


def test_typed_text_when_idle_does_not_search(telegram, controller) -> None:
    run(_dispatcher(telegram, controller).handle_update(message_update("random text")))
    assert not any(c[0] == "search_repos" for c in controller.calls)
    assert "KubeCoder" in telegram.last_text()  # idle dump


# --- AC4: blocked create renders inline -------------------------------------------------


def test_create_blocked_renders_refusal_and_creates_nothing(telegram, controller) -> None:
    controller.raise_on["create_environment"] = admission_error()
    d = _dispatcher(telegram, controller)
    d.state.begin_create(CHAT_ID, [repo_item("pvginkel/DesignAssistant")])
    run(d.handle_update(callback_update(cb(render.CB_REPO, "0"), message_id=70)))
    # the refusal is a fresh message carrying the capacity numbers + a hint (R6)
    assert "5/5" in telegram.last_text()
    assert "Stop or delete" in telegram.last_text()


# --- AC5: env actions -------------------------------------------------------------------


def test_ls_lists_then_detail_then_stop(telegram, controller) -> None:
    env = make_env("e-1", status=EnvStatus.running)
    controller.list_result = [env]
    controller.by_id = {"e-1": env}
    d = _dispatcher(telegram, controller)

    run(d.handle_update(callback_update("m:ls", message_id=80)))
    assert cb(render.CB_ENV, "e-1") in _data(telegram)

    run(d.handle_update(callback_update(cb(render.CB_ENV, "e-1"), message_id=80)))
    assert cb(render.CB_STOP, "e-1") in _data(telegram)

    run(d.handle_update(callback_update(cb(render.CB_STOP, "e-1"), message_id=80)))
    assert ("stop_environment", "e-1") in controller.calls
    assert "stopping" in telegram.last_text()


def test_delete_asks_to_confirm_then_deletes(telegram, controller) -> None:
    controller.delete_returns = None  # already-gone → success
    d = _dispatcher(telegram, controller)

    run(d.handle_update(callback_update(cb(render.CB_DELETE, "e-1"), message_id=80)))
    assert cb(render.CB_DELETE_OK, "e-1") in _data(telegram)  # confirm button
    assert ("delete_environment", "e-1") not in controller.calls  # not yet deleted

    run(d.handle_update(callback_update(cb(render.CB_DELETE_OK, "e-1"), message_id=80)))
    assert ("delete_environment", "e-1") in controller.calls
    assert "Deleted" in telegram.last_text()


def test_delete_returning_env_shows_deleting(telegram, controller) -> None:
    controller.delete_returns = make_env("e-1", status=EnvStatus.deleting)
    d = _dispatcher(telegram, controller)
    run(d.handle_update(callback_update(cb(render.CB_DELETE_OK, "e-1"), message_id=80)))
    assert "Deleting" in telegram.last_text()


def test_callback_is_acked(telegram, controller) -> None:
    controller.list_result = []
    run(_dispatcher(telegram, controller).handle_update(callback_update("m:ls", message_id=80)))
    assert telegram.answered == [("q-1", None)]


# --- tunnel -----------------------------------------------------------------------------


def test_tunnel_start_active_shows_url(telegram, controller) -> None:
    controller.tunnel = TunnelStatus(state=TunnelState.active, url="https://vscode.dev/tunnel/x")
    run(
        _dispatcher(telegram, controller).handle_update(
            callback_update(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        )
    )
    assert ("start_tunnel", "e-1") in controller.calls
    assert "vscode.dev/tunnel/x" in telegram.last_text()
    assert cb(render.CB_TUNNEL_STOP, "e-1") in _data(telegram)


def test_tunnel_login_required_then_refresh(telegram, controller) -> None:
    controller.tunnel = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
    )
    d = _dispatcher(telegram, controller)
    run(d.handle_update(callback_update(cb(render.CB_TUNNEL, "e-1"), message_id=80)))
    assert "ABCD-1234" in telegram.last_text()
    assert cb(render.CB_TUNNEL_CHECK, "e-1") in _data(telegram)

    run(d.handle_update(callback_update(cb(render.CB_TUNNEL_CHECK, "e-1"), message_id=80)))
    assert ("get_tunnel", "e-1") in controller.calls


def test_tunnel_not_running_renders_refusal(telegram, controller) -> None:
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.raise_on["start_tunnel"] = ControllerError(
        409, Problem(type="conflict", title="env is not running", status=409)
    )
    run(
        _dispatcher(telegram, controller).handle_update(
            callback_update(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        )
    )
    assert "not running" in telegram.last_text()


# --- surface ② event rendering (R4/R7) --------------------------------------------------


def test_event_for_untracked_env_broadcasts_to_allowed_chats(telegram, controller) -> None:
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, 7000}))
    d = _dispatcher(telegram, controller, settings)
    run(d.handle_event(event(EventType.stopped, make_env("e-1", status=EnvStatus.stopped))))
    posted_to = {chat_id for chat_id, _t, _b in telegram.sent}
    assert posted_to == {CHAT_ID, 7000}
    # both messages are now tracked for future in-place edits
    assert len(d.state.messages_for("e-1")) == 2


def test_event_edits_tracked_message_in_place(telegram, controller) -> None:
    d = _dispatcher(telegram, controller)
    d.state.track_message("e-1", CHAT_ID, 55)
    run(d.handle_event(event(EventType.stopped, make_env("e-1", status=EnvStatus.stopped))))
    assert telegram.sent == []  # no broadcast — edited the known message
    assert telegram.edited[-1][1] == 55
    assert "Stopped" in telegram.last_text()
    # stopped → Start/Delete buttons (R4)
    assert cb(render.CB_START, "e-1") in _data(telegram)


def test_deleted_event_edits_and_untracks(telegram, controller) -> None:
    d = _dispatcher(telegram, controller)
    d.state.track_message("e-1", CHAT_ID, 55)
    run(d.handle_event(deleted_event("e-1", "pvginkel/DesignAssistant")))
    assert "Deleted" in telegram.last_text()
    assert telegram.edited[-1][3] == []  # buttons cleared
    assert d.state.messages_for("e-1") == []  # untracked


def test_deleted_event_for_untracked_env_is_silent(telegram, controller) -> None:
    # an env the bot never showed shouldn't generate a "deleted" notification out of nowhere
    run(_dispatcher(telegram, controller).handle_event(deleted_event("ghost", "x/y")))
    assert telegram.sent == [] and telegram.edited == []

