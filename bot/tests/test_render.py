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

from .conftest import make_env, make_session, ready_env, repo_item, restarted_env, scored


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


def test_transient_detail_only_offers_back() -> None:  # BT-02
    # The transient statuses (provisioning/starting/stopping/deleting) update themselves off
    # the surface-② event path, so they offer no Refresh button — only the « back control.
    for status in (
        EnvStatus.provisioning,
        EnvStatus.starting,
        EnvStatus.stopping,
        EnvStatus.deleting,
    ):
        msg = render.env_detail(make_env(status=status))
        data = _flat_data(msg)
        # the only control is « back to the env list
        assert data == [cb(render.CB_MENU, "ls")]
        assert _flat_text(msg) == ["«"]
        # no Refresh button: no callback re-fetches this env's detail as a manual refresh
        assert cb(render.CB_ENV, "pvginkel-designassistant-a3efb1") not in data
        assert not any(d.startswith(render.CB_STOP) for d in data)


def test_no_detail_keyboard_offers_a_refresh() -> None:  # BT-02
    # Across every status, the env-detail keyboard contains no manual-refresh callback (a
    # re-fetch of the same env detail). CB_ENV only appears as the env-list tap target.
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        if status == EnvStatus.error:
            env = env.model_copy(
                update={
                    "last_error": ErrorInfo(
                        type="internal", title="boom", detail="x", time=datetime.now(UTC)
                    )
                }
            )
        data = _flat_data(render.env_detail(env))
        assert cb(render.CB_ENV, "e-1") not in data


def test_env_detail_header_carries_single_status_icon_and_word() -> None:  # BT-04 / BT-06
    # Tap-detail path (no event header): the header line is `{icon} {Word}`, the env-id line is
    # de-iconed, and there is no separate `status:` line — so the status appears exactly once.
    msg = render.env_detail(make_env("e-1", status=EnvStatus.stopped))
    icon = render._STATUS_EMOJI[EnvStatus.stopped]
    assert msg.text.startswith(f"{icon} <b>Stopped</b>")
    assert msg.text.count(icon) == 1  # icon not repeated in the body
    assert "<b>e-1</b>" in msg.text  # env id present, de-iconed
    assert f"{icon} <b>e-1</b>" not in msg.text  # the env-id line carries no status icon
    assert "status:" not in msg.text  # the old separate status line is gone


def test_env_detail_header_word_override_keeps_single_icon() -> None:  # BT-04
    # Event-edit path: the event word overrides the synthesized one (ready vs resumed), while
    # the icon still comes from the status-icon map — so it is shown once, never doubled.
    env = ready_env("e-1")
    icon = render._STATUS_EMOJI[EnvStatus.running]
    resumed = render.env_detail(env, header_word="Resumed")
    assert resumed.text.startswith(f"{icon} <b>Resumed</b>")
    assert resumed.text.count(icon) == 1
    ready = render.env_detail(env, header_word="Ready")
    assert ready.text.startswith(f"{icon} <b>Ready</b>")
    assert ready.text.count(icon) == 1


def test_env_detail_keeps_essential_lines() -> None:  # BT-06
    env = ready_env("e-1")
    msg = render.env_detail(env)
    assert "<b>e-1</b>" in msg.text  # env id
    assert "pvginkel/DesignAssistant · develop · claude-dev" in msg.text  # repo · ref · profile
    assert "e-1.home:5000" in msg.text  # port links on ready


def test_env_detail_error_keeps_detail_without_decorative_glyph() -> None:  # BT-06
    env = make_env("e-1", status=EnvStatus.error)
    env = env.model_copy(
        update={
            "last_error": ErrorInfo(
                type="internal", title="boom", detail="clone failed", time=datetime.now(UTC)
            )
        }
    )
    msg = render.env_detail(env)
    icon = render._STATUS_EMOJI[EnvStatus.error]
    assert msg.text.startswith(f"{icon} <b>Error</b>")
    assert "clone failed" in msg.text  # error detail preserved
    assert "⚠️" not in msg.text  # the decorative warning glyph is stripped


def test_env_detail_reason_rides_on_header() -> None:  # BT-06
    env = make_env("e-1", status=EnvStatus.error)
    env = env.model_copy(update={"status_reason": "node drained"})
    msg = render.env_detail(env)
    first_line = msg.text.splitlines()[0]
    assert "node drained" in first_line  # reason rides on the header line


def test_env_detail_shows_restart_reason_with_exit_code() -> None:  # BT-02
    msg = render.env_detail(restarted_env("e-1", reason="OOMKilled", exit_code=137))
    assert "Last restart: OOMKilled (exit 137)" in msg.text


def test_env_detail_restart_reason_omits_exit_code_when_absent() -> None:  # BT-02
    msg = render.env_detail(restarted_env("e-1", reason="Evicted", exit_code=None))
    assert "Last restart: Evicted" in msg.text
    assert "(exit" not in msg.text


def test_env_detail_omits_restart_line_when_no_restart() -> None:  # BT-02
    # No pod.restart (plain running env) → no restart line.
    assert "Last restart:" not in render.env_detail(ready_env("e-1")).text
    # pod absent entirely (stopped) → no restart line, no crash.
    assert "Last restart:" not in render.env_detail(make_env("e-1", status=EnvStatus.stopped)).text


def test_status_icon_map_covers_all_seven_statuses() -> None:  # BT-04
    for status in EnvStatus:
        assert status in render._STATUS_EMOJI
        # every status resolves to a non-placeholder header icon
        assert render._status_emoji(status) == render._STATUS_EMOJI[status]


def test_every_status_renders_with_one_header_icon() -> None:  # BT-04
    for status in EnvStatus:
        msg = render.env_detail(make_env("e-1", status=status))
        icon = render._STATUS_EMOJI[status]
        assert msg.text.startswith(icon)
        # the deleting status icon (🗑️) must not be double-counted, so check per-status
        assert msg.text.count(icon) == 1


def test_back_buttons_use_laquo_label() -> None:  # BT-05
    env = ready_env("e-1")
    # env-detail back, repo picker back, delete-confirm cancel, capacity back, tunnel back,
    # sessions back, session stop/clear cancels all carry the « label.
    assert "«" in _flat_text(render.env_detail(env))
    assert "«" in _flat_text(render.repo_picker([repo_item("a/b")], title="t"))
    assert "«" in _flat_text(render.repo_picker([], title="t"))
    assert "«" in _flat_text(render.delete_confirm("e-1"))
    assert "«" in _flat_text(
        render.tunnel_message("e-1", TunnelStatus(state=TunnelState.inactive))
    )
    assert "«" in _flat_text(render.sessions_view("e-1", [make_session("claude")]))
    assert "«" in _flat_text(render.sessions_view("e-1", []))
    assert "«" in _flat_text(render.session_stop_confirm("e-1", "claude"))
    assert "«" in _flat_text(render.session_clear_confirm("e-1", "claude"))


def test_action_button_labels_are_plain_text() -> None:  # BT-06
    # The retained glyphs are exactly: the per-status status icon and the « back button.
    # Every action button is otherwise plain text.
    allowed = set(render._STATUS_EMOJI.values()) | {"«"}

    def _glyphs(text: str) -> set[str]:
        return {ch for ch in text if ord(ch) > 0x2000 and ch not in {"·", "—", "“", "”", "…"}}

    keyboards = [
        render.intro(),
        render.env_list([make_env("e-1", status=EnvStatus.running)]),
        render.env_detail(ready_env("e-1")),
        render.env_detail(make_env("e-1", status=EnvStatus.stopped)),
        render.delete_confirm("e-1"),
        render.sessions_view("e-1", [make_session("claude")]),
        render.session_stop_confirm("e-1", "claude"),
        render.session_clear_confirm("e-1", "claude"),
        render.tunnel_message("e-1", TunnelStatus(state=TunnelState.inactive)),
    ]
    for msg in keyboards:
        for label in _flat_text(msg):
            assert _glyphs(label) <= allowed, label


def test_intro_buttons_are_plain_text() -> None:  # BT-06
    labels = _flat_text(render.intro())
    assert labels == ["Create", "List envs", "Capacity", "Help"]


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
