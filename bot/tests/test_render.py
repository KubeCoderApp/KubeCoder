from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_bot import render
from kubecoder_bot.render import cb, cb2
from kubecoder_contracts import (
    CapacityEnvironment,
    CapacityView,
    EnvStatus,
    ErrorInfo,
    Problem,
    SessionState,
    TunnelState,
    TunnelStatus,
)

from .conftest import make_env, make_session, ready_env, repo_item, scored


def _flat_data(msg: render.RenderedMessage) -> list[str]:
    return [b.callback_data for row in msg.buttons for b in row]


def _flat_text(msg: render.RenderedMessage) -> list[str]:
    return [b.text for row in msg.buttons for b in row]


def test_intro_lists_commands_as_buttons() -> None:
    msg = render.intro()
    assert "KubeCoder" in msg.text
    assert set(_flat_data(msg)) == {
        cb(render.CB_MENU, "create"),
        cb(render.CB_MENU, "ls"),
        cb(render.CB_MENU, "cap"),
        cb(render.CB_MENU, "help"),
    }


def test_repo_picker_indexes_candidates() -> None:
    repos = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]
    msg = render.repo_picker(repos, title="Recent")
    data = _flat_data(msg)
    assert cb(render.CB_REPO, "0") in data
    assert cb(render.CB_REPO, "1") in data
    assert "DesignAssistant" in _flat_text(msg)[0]


def test_repo_picker_empty_prompts_to_type() -> None:
    msg = render.repo_picker([], title="Matches")
    assert "type a repo name" in msg.text.lower()


def test_search_scored_repos_render_as_buttons() -> None:
    msg = render.repo_picker([scored("pvginkel/DesignAssistant", 2)], title="Matches")
    assert cb(render.CB_REPO, "0") in _flat_data(msg)


def test_env_list_empty_offers_create() -> None:
    msg = render.env_list([])
    assert _flat_data(msg) == [cb(render.CB_MENU, "create")]


def test_env_list_one_button_per_env() -> None:
    msg = render.env_list([make_env("e-1"), make_env("e-2")])
    data = _flat_data(msg)
    assert cb(render.CB_ENV, "e-1") in data
    assert cb(render.CB_ENV, "e-2") in data


def test_running_detail_has_tunnel_stop_delete() -> None:
    env = ready_env()
    msg = render.env_detail(env)
    data = _flat_data(msg)
    assert cb(render.CB_TUNNEL, env.env_id) in data
    assert cb(render.CB_STOP, env.env_id) in data
    assert cb(render.CB_DELETE, env.env_id) in data
    # R4/AC2: ready dumps the .home port links.
    assert "designassistant-a3efb1.home:5000" in msg.text


def test_stopped_detail_has_start_delete() -> None:
    msg = render.env_detail(make_env(status=EnvStatus.stopped))
    data = _flat_data(msg)
    assert any(d.startswith(render.CB_START) for d in data)
    assert any(d.startswith(render.CB_DELETE + ":") for d in data)
    assert not any(d.startswith(render.CB_STOP + ":") for d in data)


def test_error_detail_has_retry_and_shows_reason() -> None:
    env = make_env(status=EnvStatus.error)
    env = env.model_copy(
        update={
            "last_error": ErrorInfo(
                type="internal", title="boom", detail="clone failed", time=datetime.now(UTC)
            )
        }
    )
    msg = render.env_detail(env)
    assert "clone failed" in msg.text
    assert any(d.startswith(render.CB_START) for d in _flat_data(msg))  # Retry == start


def test_transient_detail_only_offers_refresh() -> None:
    msg = render.env_detail(make_env(status=EnvStatus.provisioning))
    data = _flat_data(msg)
    assert cb(render.CB_ENV, "pvginkel-designassistant-a3efb1") in data  # refresh
    assert not any(d.startswith(render.CB_STOP) for d in data)


def test_delete_confirm_yes_and_cancel() -> None:
    msg = render.delete_confirm("e-1")
    data = _flat_data(msg)
    assert cb(render.CB_DELETE_OK, "e-1") in data
    assert cb(render.CB_ENV, "e-1") in data  # cancel → back to detail


def test_tunnel_active_shows_url_and_stop() -> None:
    msg = render.tunnel_message("e-1", TunnelStatus(state=TunnelState.active, url="https://t/x"))
    assert "https://t/x" in msg.text
    assert cb(render.CB_TUNNEL_STOP, "e-1") in _flat_data(msg)


def test_tunnel_login_required_shows_code() -> None:
    status = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
    )
    msg = render.tunnel_message("e-1", status)
    assert "ABCD-1234" in msg.text
    assert "github.com/login/device" in msg.text
    assert cb(render.CB_TUNNEL_CHECK, "e-1") in _flat_data(msg)


# --- sessions ---------------------------------------------------------------------------


def test_running_detail_offers_sessions() -> None:  # TR-01
    env = ready_env()
    data = _flat_data(render.env_detail(env))
    assert cb(render.CB_SESSIONS, env.env_id) in data
    # alongside the existing running-branch actions + Back
    assert cb(render.CB_TUNNEL, env.env_id) in data
    assert cb(render.CB_STOP, env.env_id) in data
    assert cb(render.CB_DELETE, env.env_id) in data
    assert cb(render.CB_ENV, env.env_id) not in data  # Back goes to the env list, not env detail


def test_not_running_detail_omits_sessions() -> None:  # TR-02
    ses = render.CB_SESSIONS
    for status in (EnvStatus.stopped, EnvStatus.error, EnvStatus.provisioning):
        data = _flat_data(render.env_detail(make_env(status=status)))
        assert not any(d == ses or d.startswith(ses + ":") for d in data)


def test_sessions_view_lists_each_session() -> None:  # TR-03
    sessions = [
        make_session("claude", state=SessionState.running, cwd="DesignAssistant"),
        make_session(
            "claude-2", state=SessionState.stopped, cwd="DesignAssistant", summary="resume hint"
        ),
    ]
    msg = render.sessions_view("e-1", sessions)
    # text: name + state + cwd + last_activity_at.isoformat() per session; summary never shown
    for s in sessions:
        assert s.name in msg.text
        assert s.state.value in msg.text
        assert s.cwd in msg.text
        assert s.last_activity_at.isoformat() in msg.text
    assert "resume hint" not in msg.text  # summary is never rendered
    data = _flat_data(msg)
    # a Stop + a Clear per session (even the stopped one)
    assert cb2(render.CB_SESSION_STOP, "e-1", "claude") in data
    assert cb2(render.CB_SESSION_CLEAR, "e-1", "claude") in data
    assert cb2(render.CB_SESSION_STOP, "e-1", "claude-2") in data
    assert cb2(render.CB_SESSION_CLEAR, "e-1", "claude-2") in data
    # Start-new + Refresh + Back
    assert cb(render.CB_SESSION_START, "e-1") in data
    assert cb(render.CB_SESSIONS, "e-1") in data  # Refresh re-lists
    assert cb(render.CB_ENV, "e-1") in data  # Back to the env detail


def test_sessions_view_two_arg_callback_round_trips_hyphenated_name() -> None:  # TR-04
    msg = render.sessions_view("e-1", [make_session("claude-2")])
    data = _flat_data(msg)
    assert "sess:e-1:claude-2" in data  # Stop callback_data is exactly the 2-arg shape
    assert "sesc:e-1:claude-2" in data  # Clear callback_data
    for d in data:
        assert len(d.encode()) <= render.CALLBACK_DATA_MAX


def test_sessions_view_empty_offers_start_and_back() -> None:  # TR-05
    msg = render.sessions_view("e-1", [])
    assert "no session" in msg.text.lower()
    data = _flat_data(msg)
    assert cb(render.CB_SESSION_START, "e-1") in data
    assert cb(render.CB_SESSIONS, "e-1") in data  # Refresh
    assert cb(render.CB_ENV, "e-1") in data  # Back
    # no per-session rows
    assert not any(d.startswith(render.CB_SESSION_STOP + ":") for d in data)
    assert not any(d.startswith(render.CB_SESSION_CLEAR + ":") for d in data)


def test_session_stop_confirm_yes_and_cancel() -> None:  # TR-06
    msg = render.session_stop_confirm("e-1", "claude")
    assert "claude" in msg.text
    data = _flat_data(msg)
    assert "sessok:e-1:claude" in data  # confirmed Stop verb
    assert cb(render.CB_SESSIONS, "e-1") in data  # Cancel → the Sessions list


def test_session_clear_confirm_yes_and_cancel() -> None:  # TR-06
    msg = render.session_clear_confirm("e-1", "claude")
    assert "claude" in msg.text
    data = _flat_data(msg)
    assert "sescok:e-1:claude" in data  # confirmed Clear verb
    assert cb(render.CB_SESSIONS, "e-1") in data  # Cancel → the Sessions list


def test_capacity_shows_three_memory_numbers() -> None:
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        running_total_memory="56Gi",
        available_memory="4Gi",
        environments=[
            CapacityEnvironment(env_id="e-1", status=EnvStatus.running, memory_limit="8Gi")
        ],
    )
    msg = render.capacity_view(cap)
    assert "60Gi" in msg.text and "56Gi" in msg.text and "4Gi" in msg.text
    assert "e-1" in msg.text


def test_refusal_admission_renders_capacity_numbers_and_hint() -> None:
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=5,
        maxEnvironments=5,
    )
    text = render.refusal(problem)
    assert "srvk8s4" in text
    assert "5/5" in text
    assert "Stop or delete" in text


def test_refusal_generic_uses_title_and_detail() -> None:
    problem = Problem(
        type="namespace-not-whitelisted",
        title="Namespace not whitelisted",
        status=403,
        detail="owner 'acme' is not whitelisted",
    )
    text = render.refusal(problem)
    assert "Namespace not whitelisted" in text
    assert "acme" in text


def test_esc_escapes_html() -> None:
    assert render.esc("<b>&") == "&lt;b&gt;&amp;"
