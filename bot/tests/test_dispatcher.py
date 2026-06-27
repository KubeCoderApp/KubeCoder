"""Bot acceptance criteria (slices/bot.md §AC) as in-process integration tests.

Each test drives a real :class:`~telegram.Update` through ``application.process_update``
(or a surface-② event through the renderer) and asserts on the outbound Bot API payloads
captured by :class:`RecordingRequest`. The handler routing, auth gate, and conversation
state all run for real; only the network transport is stubbed.
"""

from __future__ import annotations

import pytest

from kubecoder_bot import render
from kubecoder_bot.render import cb, cb2
from kubecoder_contracts import (
    EnvStatus,
    EventType,
    RepoSyncOutcome,
    RestartDeltaField,
    SessionOpResult,
    SessionState,
    SyncMode,
    TunnelState,
    TunnelStatus,
)

from .conftest import (
    CHAT_ID,
    OTHER_CHAT_ID,
    admission_error,
    agent_notification_event,
    deleted_event,
    drive,
    event,
    make_env,
    make_session,
    make_settings,
    make_sync_result,
    ready_env,
    repo_item,
    restart_required_error,
    scored,
    synced_repo,
)

# --- AC6: authorisation -----------------------------------------------------------------


def test_idle_message_dumps_intro(controller) -> None:
    async def body(d) -> None:
        await d.message("hello")
        assert "KubeCoder" in d.rec.last_text()
        assert cb(render.CB_MENU, "create") in d.rec.last_callback_data()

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


# --- AC1: menu UX -----------------------------------------------------------------------


def test_start_and_help_render_equivalent_intro(controller) -> None:  # BT-01
    def _intro(payload: dict) -> tuple[str, list[str], list[str]]:
        text = payload["text"]
        rows = (payload.get("reply_markup") or {}).get("inline_keyboard", [])
        labels = [b["text"] for row in rows for b in row]
        data = [b["callback_data"] for row in rows for b in row]
        return text, labels, data

    async def body(d) -> None:
        await d.message("/start")
        start_intro = _intro(d.rec.sends[-1])
        await d.message("/help")
        help_intro = _intro(d.rec.sends[-1])
        # same intro text, same menu button labels, same menu callbacks
        assert start_intro == help_intro
        assert "KubeCoder" in start_intro[0]

    drive(controller, body)


def test_help_drops_create_workflow_and_shows_intro(controller) -> None:  # BT-01
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("/create")  # enter the workflow
        await d.message("/help")  # exit it (parity with /start)
        assert "KubeCoder" in d.rec.last_text()
        await d.message("desinassist")  # a typed name now dumps the intro, not a search
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert "KubeCoder" in d.rec.last_text()

    drive(controller, body)


def test_start_drops_create_workflow_and_shows_intro(controller) -> None:
    controller.recents = [repo_item("a/b")]

    async def body(d) -> None:
        await d.message("/create")  # enter the workflow
        await d.message("/start")  # exit it
        assert "KubeCoder" in d.rec.last_text()
        # workflow really ended: a typed name now dumps the intro, not a fuzzy search
        await d.message("desinassist")
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert "KubeCoder" in d.rec.last_text()

    drive(controller, body)


def test_unknown_command_shows_intro(controller) -> None:
    async def body(d) -> None:
        await d.message("/frobnicate")
        assert "KubeCoder" in d.rec.last_text()

    drive(controller, body)


def test_bare_slash_shows_intro(controller) -> None:
    async def body(d) -> None:
        await d.message("/")
        assert "KubeCoder" in d.rec.last_text()

    drive(controller, body)


# --- AC2: create by click ---------------------------------------------------------------


def test_create_shows_recent_repos_as_buttons(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]

    async def body(d) -> None:
        await d.message("/create")
        assert ("recent_repos",) in controller.calls
        assert cb(render.CB_REPO, "0") in d.rec.last_callback_data()

    drive(controller, body)


def test_menu_create_button_enters_workflow(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.tap("m:create", message_id=90)  # tap the intro's Create button
        assert ("recent_repos",) in controller.calls
        assert d.rec.of("editMessageText")[-1]["message_id"] == 90  # edited in place
        assert cb(render.CB_REPO, "0") in d.rec.last_callback_data()
        # really in the workflow: a typed name now fuzzy-searches
        controller.matches = [scored("pvginkel/DesignAssistant", 1)]
        await d.message("desin")
        assert ("search_repos", "desin") in controller.calls

    drive(controller, body)


def test_pick_repo_creates_env_and_ready_event_updates_message(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("/create")
        # tap the repo button — the callback carries the message (id 70) that held it
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        assert "Creating" in d.rec.last_text()

        env = ready_env()
        await d.event(event(EventType.ready, env))
        # the SAME message (id 70) is edited in place, now with links + a Tunnel button
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70
        assert "Ready" in d.rec.last_text()
        assert f"{env.env_id}.home:5000" in d.rec.last_text()
        assert cb(render.CB_TUNNEL, env.env_id) in d.rec.last_callback_data()

    drive(controller, body)


# --- AC3: create by fuzzy type ----------------------------------------------------------


def test_typed_text_during_create_triggers_fuzzy_search(controller) -> None:
    controller.matches = [scored("pvginkel/DesignAssistant", 2)]

    async def body(d) -> None:
        await d.message("/create")  # in /create, awaiting a repo
        await d.message("desinassist")
        assert ("search_repos", "desinassist") in controller.calls
        assert cb(render.CB_REPO, "0") in d.rec.last_callback_data()
        assert any("DesignAssistant" in t for t in d.rec.last_button_text())

    drive(controller, body)


def test_typed_text_when_idle_does_not_search(controller) -> None:
    async def body(d) -> None:
        await d.message("random text")
        assert not any(c[0] == "search_repos" for c in controller.calls)
        assert "KubeCoder" in d.rec.last_text()  # idle dump

    drive(controller, body)


# --- AC4: blocked create renders inline -------------------------------------------------


def test_create_blocked_renders_refusal_and_creates_nothing(controller) -> None:
    controller.recents = [repo_item("pvginkel/DesignAssistant")]
    controller.raise_on["create_environment"] = admission_error()

    async def body(d) -> None:
        await d.message("/create")
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        # the refusal is a fresh message carrying the capacity numbers + a hint (R6)
        assert "5/5" in d.rec.last_text()
        assert "Stop or delete" in d.rec.last_text()

    drive(controller, body)


# --- slice 010 R4/R5: confirm before creating on a fuzzy match ---------------------------


def test_fuzzy_pick_confirms_and_creates_nothing_yet(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1), scored("pvginkel/Other", 3)]

    async def body(d) -> None:
        await d.message("/create")
        await d.message("desin")  # fuzzy search → two matches
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        # the confirm names the exact repo + offers confirm/back, and creates NOTHING yet
        assert "pvginkel/DesignAssistant" in d.rec.last_text()
        assert cb(render.CB_REPO_OK, "0") in d.rec.last_callback_data()
        assert render.cb(render.CB_REPO_BACK) in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)

    drive(controller, body)


def test_fuzzy_pick_single_match_still_confirms(controller) -> None:  # R4 (single match)
    controller.matches = [scored("pvginkel/DesignAssistant", 0)]

    async def body(d) -> None:
        await d.message("/create")
        await d.message("designassistant")  # one exact-ish match
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        # even a single match is confirmed — no auto-create, no create-on-first-tap
        assert "pvginkel/DesignAssistant" in d.rec.last_text()
        assert cb(render.CB_REPO_OK, "0") in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)

    drive(controller, body)


def test_fuzzy_confirm_yes_creates_named_repo(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1)]

    async def body(d) -> None:
        await d.message("/create")
        await d.message("desin")
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        await d.tap(cb(render.CB_REPO_OK, "0"), message_id=70)
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        assert "Creating" in d.rec.last_text()
        # the create edited the same message in place
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70

    drive(controller, body)


def test_fuzzy_confirm_back_returns_to_matches_and_creates_nothing(controller) -> None:  # R4
    controller.matches = [scored("pvginkel/DesignAssistant", 1), scored("pvginkel/Other", 3)]

    async def body(d) -> None:
        await d.message("/create")
        await d.message("desin")
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        await d.tap(render.cb(render.CB_REPO_BACK), message_id=70)
        # back re-renders the matches list (from persisted candidates) with its title
        assert "Matches" in d.rec.last_text()
        assert "desin" in d.rec.last_text()
        assert cb(render.CB_REPO, "0") in d.rec.last_callback_data()
        assert cb(render.CB_REPO, "1") in d.rec.last_callback_data()
        assert not any(c[0] == "create_environment" for c in controller.calls)
        assert not any(c[0] == "search_repos" and c[1] != "desin" for c in controller.calls)

    drive(controller, body)


def test_recents_pick_still_creates_on_single_tap(controller) -> None:  # R5
    controller.recents = [repo_item("pvginkel/DesignAssistant")]

    async def body(d) -> None:
        await d.message("/create")
        await d.tap(cb(render.CB_REPO, "0"), message_id=70)
        # a recents pick is an explicit selection → one-tap direct create, no confirm
        assert ("create_environment", "pvginkel/DesignAssistant") in controller.calls
        assert "Creating" in d.rec.last_text()
        assert cb(render.CB_REPO_OK, "0") not in d.rec.last_callback_data()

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
    controller.delete_returns = None  # already-gone → success

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE, "e-1"), message_id=80)
        assert cb(render.CB_DELETE_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert ("delete_environment", "e-1") not in controller.calls  # not yet deleted

        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert ("delete_environment", "e-1") in controller.calls
        assert "Deleted" in d.rec.last_text()

    drive(controller, body)


def test_delete_already_gone_shows_deleted_with_back_label(controller) -> None:  # BT-05
    controller.delete_returns = None  # 404-on-delete-as-success → already gone

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert ("delete_environment", "e-1") in controller.calls
        text = d.rec.last_text()
        assert "Deleted" in text and "e-1" in text
        # the inline 404-on-delete back control carries the « Back label, not just the callback
        rows = (d.rec.sends[-1].get("reply_markup") or {}).get("inline_keyboard", [])
        buttons = [(b["text"], b["callback_data"]) for row in rows for b in row]
        assert ("« Back", cb(render.CB_MENU, "ls")) in buttons
        assert d.state.messages_for("e-1") == []  # env untracked

    drive(controller, body)


def test_delete_returning_env_shows_deleting(controller) -> None:
    controller.delete_returns = make_env("e-1", status=EnvStatus.deleting)

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)
        assert "Deleting" in d.rec.last_text()

    drive(controller, body)


def test_reset_asks_to_confirm_then_resets(controller) -> None:  # BT-02 / BT-03
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.stopped)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_RESET, "e-1"), message_id=80)
        assert cb(render.CB_RESET_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
        assert ("reset_environment", "e-1") not in controller.calls  # not yet reset

        await d.tap(cb(render.CB_RESET_OK, "e-1"), message_id=80)
        assert ("reset_environment", "e-1") in controller.calls  # confirm DOES reset
        assert "Starting" in d.rec.last_text()  # reset sets op=start → Starting…

    drive(controller, body)


def test_stop_asks_to_confirm_then_stops(controller) -> None:  # BT-01
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_STOP, "e-1"), message_id=80)
        assert cb(render.CB_STOP_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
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
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_KILL, "e-1"), message_id=80)
        assert cb(render.CB_KILL_OK, "e-1") in d.rec.last_callback_data()  # confirm button
        assert cb(render.CB_ENV, "e-1") in d.rec.last_callback_data()  # cancel → env detail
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


def test_kill_refusal_surfaces_inline(controller) -> None:  # BT-03 / RE-01
    # A controller refusal on Kill surfaces inline via _refuse, like every other lifecycle refusal.
    controller.raise_on["kill_environment"] = admission_error()

    async def body(d) -> None:
        await d.tap(cb(render.CB_KILL_OK, "e-1"), message_id=80)
        assert ("kill_environment", "e-1") in controller.calls
        assert "capacity" in d.rec.last_text().lower()  # the refusal rendered inline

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
    # place on the tracked message (start_tunnel → get_environment → render.env_detail).
    controller.tunnel = TunnelStatus(state=TunnelState.starting)
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        # start THEN get, in order
        relevant = [c for c in controller.calls if c[0] in ("start_tunnel", "get_environment")]
        assert relevant == [("start_tunnel", "e-1"), ("get_environment", "e-1")]
        # the env detail is edited in place on the tracked message; it is tracked
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.state.messages_for("e-1") == [(CHAT_ID, 80)]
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


def test_tunnel_login_required_posts_one_off_message(controller) -> None:  # BT-04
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
        # the device-login info arrives as a fresh, button-less one-off message
        login = d.rec.of("sendMessage")
        assert len(login) == 1
        assert "ABCD-1234" in login[-1]["text"]
        assert "github.com/login/device" in login[-1]["text"]
        assert "reply_markup" not in login[-1]  # one-off, no buttons

    drive(controller, body)


def test_tunnel_start_refusal_renders_inline(controller) -> None:  # BT-02 (refusal)
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.raise_on["start_tunnel"] = ControllerError(
        409, Problem(type="conflict", title="env is not running", status=409)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_TUNNEL, "e-1"), message_id=80)
        # a start refusal renders inline via _refuse; no get_environment is reached
        assert "not running" in d.rec.last_text()
        assert not any(c[0] == "get_environment" for c in controller.calls)

    drive(controller, body)


# --- sessions ---------------------------------------------------------------------------


def _op(name: str = "claude-2", state: SessionState = SessionState.running) -> SessionOpResult:
    return SessionOpResult(name=name, state=state, session_id="sid")


def test_open_sessions_lists(controller) -> None:  # TD-01
    controller.sessions = [
        make_session("claude", state=SessionState.running),
        make_session("claude-2", state=SessionState.stopped),
    ]

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert ("list_sessions", "e-1") in controller.calls
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # edited in place
        text = d.rec.last_text()
        assert "claude" in text and "claude-2" in text
        data = d.rec.last_callback_data()
        assert cb(render.CB_SESSION_START, "e-1") in data
        assert cb2(render.CB_SESSION_STOP, "e-1", "claude") in data
        assert cb2(render.CB_SESSION_CLEAR, "e-1", "claude") in data
        assert cb(render.CB_SESSIONS, "e-1") in data  # Refresh
        assert cb(render.CB_ENV, "e-1") in data  # Back

    drive(controller, body)


def test_start_new_is_direct_then_relists(controller) -> None:  # TD-02
    controller.session_op = _op()
    controller.sessions = [make_session("claude")]

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)
        # start runs immediately (no confirm) then re-lists
        verbs = [c for c in controller.calls if c[0] in ("start_session", "list_sessions")]
        assert verbs == [("start_session", "e-1"), ("list_sessions", "e-1")]

    drive(controller, body)


def test_stop_shows_confirm_then_calls_on_yes(controller) -> None:  # TD-03 + TD-04
    controller.sessions = [make_session("claude")]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION_STOP, "e-1", "claude"), message_id=80)
        # the confirm is shown; nothing called yet
        data = d.rec.last_callback_data()
        assert cb2(render.CB_SESSION_STOP_OK, "e-1", "claude") in data  # Yes
        assert cb(render.CB_SESSIONS, "e-1") in data  # Cancel
        assert not any(c[0] == "stop_session" for c in controller.calls)

        await d.tap(cb2(render.CB_SESSION_STOP_OK, "e-1", "claude"), message_id=80)
        ops = [c for c in controller.calls if c[0] in ("stop_session", "list_sessions")]
        assert ops == [("stop_session", "e-1", "claude"), ("list_sessions", "e-1")]

    drive(controller, body)


def test_clear_confirm_then_yes_round_trips_hyphenated_name(controller) -> None:  # TD-05
    controller.session_op = _op("claude-2")
    controller.sessions = [make_session("claude-2")]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION_CLEAR, "e-1", "claude-2"), message_id=80)
        data = d.rec.last_callback_data()
        assert cb2(render.CB_SESSION_CLEAR_OK, "e-1", "claude-2") in data
        assert not any(c[0] == "clear_session" for c in controller.calls)

        await d.tap(cb2(render.CB_SESSION_CLEAR_OK, "e-1", "claude-2"), message_id=80)
        ops = [c for c in controller.calls if c[0] in ("clear_session", "list_sessions")]
        assert ops == [("clear_session", "e-1", "claude-2"), ("list_sessions", "e-1")]

    drive(controller, body)


def test_cancel_on_confirm_makes_no_op_call_and_relists(controller) -> None:  # TD-06
    controller.sessions = [make_session("claude")]

    async def body(d) -> None:
        await d.tap(cb2(render.CB_SESSION_STOP, "e-1", "claude"), message_id=80)  # confirm shown
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)  # Cancel → re-list
        assert not any(c[0] == "stop_session" for c in controller.calls)
        assert ("list_sessions", "e-1") in controller.calls
        # the Sessions view is shown again (Start-new present)
        assert cb(render.CB_SESSION_START, "e-1") in d.rec.last_callback_data()

    drive(controller, body)


def test_session_refusal_renders_inline(controller) -> None:  # TD-07
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.raise_on["list_sessions"] = ControllerError(
        409, Problem(type="conflict", title="env is not running", status=409)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert "not running" in d.rec.last_text()  # inline refusal; no crash

    drive(controller, body)


def test_session_op_refusal_renders_inline(controller) -> None:  # TD-07 (op path)
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.raise_on["start_session"] = ControllerError(
        502, Problem(type="worker-unreachable", title="worker unreachable", status=502)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSION_START, "e-1"), message_id=80)
        assert "worker unreachable" in d.rec.last_text()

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
    controller.sessions = []

    async def body(d) -> None:
        await d.tap(cb(render.CB_SESSIONS, "e-1"), message_id=80)
        assert ("list_sessions", "e-1") in controller.calls
        data = d.rec.last_callback_data()
        assert cb(render.CB_SESSION_START, "e-1") in data
        assert cb(render.CB_ENV, "e-1") in data
        assert "no session" in d.rec.last_text().lower()

    drive(controller, body)


# --- sync -------------------------------------------------------------------------------


def test_sync_tap_fires_safe_sync(controller) -> None:  # TS-02-01 / BT-01
    controller.sync_result = make_sync_result(repos=[synced_repo()], restart_needed=[])

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC, "e-1"), message_id=80)
        assert ("sync_environment", "e-1", SyncMode.safe_sync) in controller.calls

    drive(controller, body)


def test_sync_restart_required_shows_dialog(controller) -> None:  # TS-02-02 / BT-02
    controller.raise_on["sync_environment"] = restart_required_error(
        [RestartDeltaField.services, RestartDeltaField.ports]
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC, "e-1"), message_id=80)
        # the dialog is an edit of the tapped message (in place), not a fresh refusal send
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert d.rec.of("sendMessage") == []  # the generic _refuse (a sendMessage) did NOT fire
        data = d.rec.last_callback_data()
        assert cb(render.CB_SYNC_RESTART, "e-1") in data
        assert cb(render.CB_SYNC_ONLY, "e-1") in data
        assert cb(render.CB_ENV, "e-1") in data  # abort
        text = d.rec.last_text()
        assert "services / sidecars" in text and "exposed ports" in text
        # branch on the slug, not the status: exactly one safe-sync call, nothing else fired
        sync_calls = [c for c in controller.calls if c[0] == "sync_environment"]
        assert sync_calls == [("sync_environment", "e-1", SyncMode.safe_sync)]
        assert not any(c[0] == "get_environment" for c in controller.calls)

    drive(controller, body)


def test_sync_abort_does_no_sync_or_restart(controller) -> None:  # TS-02-03 / BT-02
    controller.raise_on["sync_environment"] = restart_required_error([RestartDeltaField.services])
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.running)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC, "e-1"), message_id=80)  # dialog shown (one safe-sync)
        await d.tap(cb(render.CB_ENV, "e-1"), message_id=80)  # abort → back to env detail
        # the abort re-rendered the env detail (a GET), no further sync_environment call
        assert ("get_environment", "e-1") in controller.calls
        sync_calls = [c for c in controller.calls if c[0] == "sync_environment"]
        assert sync_calls == [("sync_environment", "e-1", SyncMode.safe_sync)]  # only the first

    drive(controller, body)


def test_sync_restart_full_sync_then_gets_and_rerenders(controller) -> None:  # TS-02-04 / BT-03
    controller.sync_result = make_sync_result(mode=SyncMode.full_sync, restart_performed=True)
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_RESTART, "e-1"), message_id=80)
        # full-sync THEN get_environment, in order
        relevant = [c for c in controller.calls if c[0] in ("sync_environment", "get_environment")]
        assert relevant == [
            ("sync_environment", "e-1", SyncMode.full_sync),
            ("get_environment", "e-1"),
        ]
        # the tracked detail message is edited in place with the (transient) env detail
        edits = d.rec.of("editMessageText")
        assert edits[-1]["message_id"] == 80
        assert "Starting" in edits[-1]["text"]
        assert d.state.messages_for("e-1") == [(CHAT_ID, 80)]  # message tracked

    drive(controller, body)


def test_sync_restart_no_skip_still_surfaces_outcomes(controller) -> None:  # BT-05 (no regression)
    # A full-sync that skips nothing still re-renders the detail in place AND posts its per-repo
    # outcomes as a fresh, button-less follow-up message.
    controller.sync_result = make_sync_result(
        mode=SyncMode.full_sync,
        repos=[synced_repo("DesignAssistant", RepoSyncOutcome.pulled)],
        restart_performed=True,
    )
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_RESTART, "e-1"), message_id=80)
        # in-place env-detail re-render is intact (no regression)
        assert "Starting" in d.rec.of("editMessageText")[-1]["text"]
        # the outcomes arrive as a fresh follow-up sendMessage with no inline keyboard
        report = d.rec.of("sendMessage")
        assert len(report) == 1
        assert "DesignAssistant" in report[-1]["text"]
        assert "pulled" in report[-1]["text"]
        assert "reply_markup" not in report[-1]  # button-less pure report (no « nav control)

    drive(controller, body)


def test_sync_restart_skip_is_visible_after_restart(controller) -> None:  # BT-05
    controller.sync_result = make_sync_result(
        mode=SyncMode.full_sync,
        repos=[
            synced_repo("DesignAssistant", RepoSyncOutcome.pulled),
            synced_repo("LibC", RepoSyncOutcome.skipped, reason="uncommitted changes"),
        ],
        restart_performed=True,
    )
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_RESTART, "e-1"), message_id=80)
        # the detail re-render edits the tracked message in place
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        # the skip (path + reason) is visible in the fresh follow-up report
        report = d.rec.of("sendMessage")[-1]["text"]
        assert "LibC" in report
        assert "skipped" in report
        assert "uncommitted changes" in report  # the no-clobber skip reason

    drive(controller, body)


def test_sync_restart_lifecycle_event_lands_it(controller) -> None:  # TS-02-05 / BT-03
    controller.sync_result = make_sync_result(mode=SyncMode.full_sync, restart_performed=True)
    controller.by_id = {"e-1": make_env("e-1", status=EnvStatus.starting)}

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_RESTART, "e-1"), message_id=80)
        sends_before = len(d.rec.of("sendMessage"))  # the per-repo follow-up report
        # the env is tracked; the restart's ready lifecycle event edits the tracked message
        await d.event(event(EventType.ready, ready_env("e-1")))
        # the event edits in place — no further broadcast send beyond the earlier report
        assert len(d.rec.of("sendMessage")) == sends_before
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        assert "Ready" in d.rec.last_text()  # the ready-event header word
        # it landed on a running env — the running-only Sync button is back
        assert cb(render.CB_SYNC, "e-1") in d.rec.last_callback_data()

    drive(controller, body)


def test_sync_only_partial_sync_reports_left_unapplied(controller) -> None:  # TS-02-06 / BT-06
    controller.sync_result = make_sync_result(
        mode=SyncMode.partial_sync,
        repos=[synced_repo("LibC", RepoSyncOutcome.skipped, reason="uncommitted changes")],
        restart_needed=[RestartDeltaField.secrets],
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_ONLY, "e-1"), message_id=80)
        assert ("sync_environment", "e-1", SyncMode.partial_sync) in controller.calls
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80  # in place
        text = d.rec.last_text()
        assert "Left unapplied" in text
        assert "secret mappings" in text
        assert "uncommitted changes" in text  # the skip reason

    drive(controller, body)


def test_sync_no_delta_completes_silently_in_place(controller) -> None:  # TS-02-07 / BT-04
    controller.sync_result = make_sync_result(
        repos=[
            synced_repo("DesignAssistant", RepoSyncOutcome.pulled),
            synced_repo("LibC", RepoSyncOutcome.skipped, reason="diverged remote"),
        ],
        restart_needed=[],
    )

    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 80)
        await d.tap(cb(render.CB_SYNC, "e-1"), message_id=80)
        assert ("sync_environment", "e-1", SyncMode.safe_sync) in controller.calls
        # no dialog; the result sub-view edits the SAME tracked message in place
        assert d.rec.of("sendMessage") == []
        assert d.rec.of("editMessageText")[-1]["message_id"] == 80
        text = d.rec.last_text()
        assert "diverged remote" in text  # the no-clobber skip reason
        assert cb(render.CB_SYNC_RESTART, "e-1") not in d.rec.last_callback_data()  # no dialog

    drive(controller, body)


def test_sync_not_running_409_renders_inline_refusal(controller) -> None:  # TS-02-08 / D-Q3
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    # a not-running 409 conflict — same status as restart-required, a DIFFERENT type slug
    controller.raise_on["sync_environment"] = ControllerError(
        409, Problem(type="conflict", title="env is not running", status=409)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC, "e-1"), message_id=80)
        # re-raised → the existing R6 inline refusal (a fresh sendMessage), NOT the dialog
        assert "not running" in d.rec.last_text()
        assert d.rec.of("sendMessage")  # the refusal is a fresh send
        assert cb(render.CB_SYNC_RESTART, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


def test_sync_restart_full_sync_failure_propagates_to_refuse(controller) -> None:  # TS-02-09
    from kubecoder_bot.controller_client import ControllerError
    from kubecoder_contracts import Problem

    controller.raise_on["sync_environment"] = ControllerError(
        422, Problem(type="validation-error", title="malformed manifest", status=422)
    )

    async def body(d) -> None:
        await d.tap(cb(render.CB_SYNC_RESTART, "e-1"), message_id=80)
        # a genuine full-sync failure is a refusal, not the dialog
        assert "malformed manifest" in d.rec.last_text()
        assert not any(c[0] == "get_environment" for c in controller.calls)

    drive(controller, body)


# --- surface ② event rendering (R4/R7) --------------------------------------------------


def test_event_for_untracked_env_broadcasts_to_allowed_chats(controller) -> None:
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, 7000}))

    async def body(d) -> None:
        await d.event(event(EventType.stopped, make_env("e-1", status=EnvStatus.stopped)))
        posted_to = {p["chat_id"] for p in d.rec.of("sendMessage")}
        assert posted_to == {CHAT_ID, 7000}
        # both messages are now tracked for future in-place edits
        assert len(d.state.messages_for("e-1")) == 2

    drive(controller, body, settings=settings)


def test_event_edits_tracked_message_in_place(controller) -> None:
    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 55)
        await d.event(event(EventType.stopped, make_env("e-1", status=EnvStatus.stopped)))
        assert d.rec.of("sendMessage") == []  # no broadcast — edited the known message
        assert d.rec.of("editMessageText")[-1]["message_id"] == 55
        assert "Stopped" in d.rec.last_text()
        assert cb(render.CB_START, "e-1") in d.rec.last_callback_data()  # stopped → Start/Delete

    drive(controller, body)


def test_error_event_edits_tracked_message_in_place(controller) -> None:  # BT-03
    from datetime import UTC, datetime

    from kubecoder_contracts import ErrorInfo

    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 70)
        env = make_env("e-1", status=EnvStatus.error).model_copy(
            update={
                "last_error": ErrorInfo(
                    type="internal", title="boom", detail="clone failed", time=datetime.now(UTC)
                )
            }
        )
        await d.event(event(EventType.error, env))
        assert d.rec.of("sendMessage") == []  # edited in place, not broadcast
        assert d.rec.of("editMessageText")[-1]["message_id"] == 70
        assert "Failed" in d.rec.last_text()  # the error event word
        assert "clone failed" in d.rec.last_text()  # error detail surfaced
        # error → Retry/Delete buttons replace the transient keyboard, no manual Refresh
        assert cb(render.CB_START, "e-1") in d.rec.last_callback_data()
        assert cb(render.CB_ENV, "e-1") not in d.rec.last_callback_data()

    drive(controller, body)


def test_stopped_event_shows_status_icon_exactly_once(controller) -> None:  # BT-04
    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 55)
        await d.event(event(EventType.stopped, make_env("e-1", status=EnvStatus.stopped)))
        text = d.rec.last_text()
        pause = render._STATUS_EMOJI[EnvStatus.stopped]
        assert "Stopped" in text
        assert text.count(pause) == 1  # icon in the header only, not also in the body

    drive(controller, body)


# --- transient-state progress events (slice 021) ----------------------------------------

# Each transient event carries a full Environment snapshot in the matching status; the bot
# renders the polished in-progress word from render._STATUS_WORD plus its status icon.
_TRANSIENT_EVENTS = [
    (EventType.stopping, EnvStatus.stopping, "Stopping…"),
    (EventType.starting, EnvStatus.starting, "Starting…"),
    (EventType.deleting, EnvStatus.deleting, "Deleting…"),
]


@pytest.mark.parametrize(("event_type", "status", "word"), _TRANSIENT_EVENTS)
def test_transient_event_edits_tracked_message_in_place(
    controller, event_type, status, word
) -> None:  # BT-01
    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 55)
        await d.event(event(event_type, make_env("e-1", status=status)))
        assert d.rec.of("sendMessage") == []  # no broadcast — edited the known message
        assert d.rec.of("editMessageText")[-1]["message_id"] == 55
        text = d.rec.last_text()
        assert word in text  # the polished in-progress word
        assert render._STATUS_EMOJI[status] in text  # the transient status icon

    drive(controller, body)


@pytest.mark.parametrize(("event_type", "status", "word"), _TRANSIENT_EVENTS)
def test_transient_event_for_untracked_env_broadcasts(
    controller, event_type, status, word
) -> None:  # BT-01
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, 7000}))

    async def body(d) -> None:
        await d.event(event(event_type, make_env("e-1", status=status)))
        posted_to = {p["chat_id"] for p in d.rec.of("sendMessage")}
        assert posted_to == {CHAT_ID, 7000}  # broadcast to every allow-listed chat
        assert word in d.rec.last_text()
        # both messages are now tracked for future in-place edits
        assert len(d.state.messages_for("e-1")) == 2

    drive(controller, body, settings=settings)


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

        await d.event(event(EventType.stopping, make_env("e-1", status=EnvStatus.stopping)))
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

        await d.event(event(EventType.starting, make_env("e-1", status=EnvStatus.starting)))
        assert tap_word in d.rec.last_text()  # identical word — no flicker

    drive(controller, body)


def test_deleting_tap_and_event_render_same_word(controller) -> None:  # BT-01 (no-flicker)
    controller.delete_returns = make_env("e-1", status=EnvStatus.deleting)

    async def body(d) -> None:
        await d.tap(cb(render.CB_DELETE_OK, "e-1"), message_id=80)  # → deleting env returned
        tap_word = render._STATUS_WORD[EnvStatus.deleting]
        assert tap_word in d.rec.last_text()

        await d.event(event(EventType.deleting, make_env("e-1", status=EnvStatus.deleting)))
        assert tap_word in d.rec.last_text()  # identical word — no flicker

    drive(controller, body)


def test_deleted_event_edits_and_untracks(controller) -> None:
    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 55)
        await d.event(deleted_event("e-1", "pvginkel/DesignAssistant"))
        assert "Deleted" in d.rec.last_text()
        assert d.rec.last_callback_data() == []  # buttons cleared
        assert d.state.messages_for("e-1") == []  # untracked

    drive(controller, body)


def test_deleted_event_for_untracked_env_is_silent(controller) -> None:
    async def body(d) -> None:
        await d.event(deleted_event("ghost", "x/y"))
        assert d.rec.sends == []

    drive(controller, body)


def test_agent_notification_broadcasts_fresh_untracked_html(controller) -> None:
    settings = make_settings(allowed_chat_ids=frozenset({CHAT_ID, OTHER_CHAT_ID}))

    async def body(d) -> None:
        await d.event(agent_notification_event("e-1", "Build <b>done</b>"))
        sends = d.rec.of("sendMessage")
        # one fresh broadcast per allow-listed chat, scoped to the event's env
        assert {p["chat_id"] for p in sends} == {CHAT_ID, OTHER_CHAT_ID}
        for p in sends:
            assert p["parse_mode"] == "HTML"
            assert "<b>e-1</b>" in p["text"]  # env-scoping label
            assert "Build <b>done</b>" in p["text"]  # agent markup passed through verbatim
            assert "&lt;b&gt;done&lt;/b&gt;" not in p["text"]  # not escaped
        # never edits a tracked detail message and never tracks the notification
        assert d.rec.of("editMessageText") == []
        assert d.state.messages_for("e-1") == []

    drive(controller, body, settings=settings)
