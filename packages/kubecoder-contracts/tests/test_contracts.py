"""Round-trip tests for the shared wire models: camelCase JSON ↔ snake_case fields,
the event-data union, manifest parsing, and the worker input contract.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from kubecoder_contracts import (
    AgentNotificationData,
    AgentNotificationForward,
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    Endpoints,
    Environment,
    EnvironmentDeletedData,
    EnvStatus,
    EventEnvelope,
    EventType,
    GithubCapability,
    GithubLevel,
    Manifest,
    McpToolDefinition,
    NotificationKind,
    PodInfo,
    PodRestart,
    RuntimeState,
    ServiceSelector,
    SessionEntry,
    SessionListResponse,
    SessionOpResult,
    SessionRegistryStatus,
    SessionState,
    SessionView,
    Storage,
    WorkerEnvConfig,
    tool_definitions,
)


def _sample_environment() -> Environment:
    return Environment(
        env_id="pvginkel-designassistant-a3efb1",
        repo="pvginkel/DesignAssistant",
        ref="develop",
        profile="claude-dev",
        status=EnvStatus.running,
        capabilities=Capabilities(
            claude_code=ClaudeCodeCapability(enabled=True, session_state="running"),
            code_tunnel=CodeTunnelCapability(enabled=True, auto_start=False, state="inactive"),
            github=GithubCapability(level=GithubLevel.rw),
        ),
        endpoints=Endpoints(
            dns_name="pvginkel-designassistant-a3efb1.home",
            load_balancer_ip="10.2.1.37",
        ),
        memory_limit="8Gi",
        storage=Storage(env_folder="/zpool-dev/pvginkel-designassistant-a3efb1"),
        created_at=datetime(2026, 6, 16, 18, 24, 55, tzinfo=UTC),
        updated_at=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
    )


def test_environment_serialises_camel_case() -> None:
    env = _sample_environment()
    data = env.model_dump(by_alias=True)
    assert data["envId"] == "pvginkel-designassistant-a3efb1"
    assert data["memoryLimit"] == "8Gi"
    assert data["endpoints"]["loadBalancerIP"] == "10.2.1.37"
    assert data["capabilities"]["claudeCode"]["sessionState"] == "running"


def test_environment_round_trips_from_camel_case() -> None:
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    again = Environment.model_validate(wire)
    assert again == env


def test_event_data_union_picks_environment() -> None:
    env = _sample_environment()
    ev = EventEnvelope(
        id="0f8c",
        type=EventType.ready,
        time=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
        env_id=env.env_id,
        data=env,
    )
    wire = ev.model_dump(by_alias=True)
    parsed = EventEnvelope.model_validate(wire)
    assert isinstance(parsed.data, Environment)
    assert parsed.data.env_id == env.env_id


def test_event_data_union_picks_deleted() -> None:
    ev = EventEnvelope(
        id="abc",
        type=EventType.deleted,
        time=datetime(2026, 6, 16, 18, 30, 0, tzinfo=UTC),
        env_id="pvginkel-designassistant-a3efb1",
        data=EnvironmentDeletedData(
            env_id="pvginkel-designassistant-a3efb1", repo="pvginkel/DesignAssistant"
        ),
    )
    parsed = EventEnvelope.model_validate(ev.model_dump(by_alias=True))
    assert isinstance(parsed.data, EnvironmentDeletedData)
    assert parsed.data.repo == "pvginkel/DesignAssistant"


def test_pod_info_restart_null_when_absent() -> None:
    # CN-01: a clean pod carries no restart reason.
    pod = PodInfo(phase="Running", ready=True, node_name="srvk8s4", restart_count=0)
    wire = pod.model_dump(by_alias=True)
    assert pod.restart is None
    assert wire["restart"] is None


def test_pod_info_restart_round_trips_camel_case() -> None:
    # CN-01: the restart reason + exit code round-trip snake_case <-> camelCase.
    pod = PodInfo(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        restart_count=2,
        restart=PodRestart(reason="OOMKilled", exit_code=137),
    )
    wire = pod.model_dump(by_alias=True)
    assert wire["restartCount"] == 2
    assert wire["restart"] == {"reason": "OOMKilled", "exitCode": 137}
    assert PodInfo.model_validate(wire) == pod


def test_pod_info_restart_exit_code_optional() -> None:
    # CN-01: a reason without an exit code (e.g. CrashLoopBackOff/Evicted) is valid.
    pod = PodInfo(
        phase="Running",
        ready=True,
        restart_count=5,
        restart=PodRestart(reason="CrashLoopBackOff"),
    )
    wire = pod.model_dump(by_alias=True)
    assert wire["restart"] == {"reason": "CrashLoopBackOff", "exitCode": None}
    assert PodInfo.model_validate(wire) == pod


def test_event_data_union_picks_environment_on_restarted() -> None:
    # CN-02: an environment.restarted envelope validates with a full Environment in data,
    # the restart reason riding on the embedded pod.
    env = _sample_environment()
    env.pod = PodInfo(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        restart_count=1,
        restart=PodRestart(reason="OOMKilled", exit_code=137),
    )
    ev = EventEnvelope(
        id="r3st",
        type=EventType.restarted,
        time=datetime(2026, 6, 20, 9, 15, 0, tzinfo=UTC),
        env_id=env.env_id,
        data=env,
    )
    parsed = EventEnvelope.model_validate(ev.model_dump(by_alias=True))
    assert parsed.type is EventType.restarted
    assert isinstance(parsed.data, Environment)
    assert parsed.data.pod is not None
    assert parsed.data.pod.restart is not None
    assert parsed.data.pod.restart.reason == "OOMKilled"
    assert parsed.data.pod.restart.exit_code == 137


def test_manifest_parses_mixed_service_forms() -> None:
    raw = {
        "profile": "claude-dev",
        "ref": "develop",
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["postgres", {"use": "minio", "expose": [9000]}],
        "secrets": {"OPENAI_API_KEY": "openai-api-key"},
        "setup": ["uv sync"],
        "preamble": {"facts": ["The web app serves on :5000."]},
        "ports": [{"name": "web", "port": 5000, "type": "http"}],
    }
    manifest = Manifest.model_validate(raw)
    assert manifest.cwd == "DesignAssistant"
    assert manifest.capabilities.github == GithubLevel.rw
    assert manifest.services[0] == "postgres"
    assert isinstance(manifest.services[1], ServiceSelector)
    assert manifest.services[1].expose == [9000]
    assert manifest.secrets["OPENAI_API_KEY"] == "openai-api-key"


def test_github_level_rejects_ro() -> None:
    # CN-02: the `ro` level is gone; a manifest or worker input declaring it is rejected
    # with the default StrEnum ValidationError, surfacing both `ro` and the permitted set.
    with pytest.raises(ValidationError) as manifest_exc:
        Manifest.model_validate({"capabilities": {"github": "ro"}})
    manifest_err = manifest_exc.value.errors()[0]
    assert manifest_err["input"] == "ro"
    manifest_msg = str(manifest_exc.value)
    assert "'none'" in manifest_msg
    assert "'rw'" in manifest_msg

    with pytest.raises(ValidationError) as worker_exc:
        WorkerEnvConfig.model_validate(
            {
                "envId": "pvginkel-designassistant-a3efb1",
                "cwd": "DesignAssistant",
                "github": {"level": "ro"},
            }
        )
    worker_err = worker_exc.value.errors()[0]
    assert worker_err["input"] == "ro"
    worker_msg = str(worker_exc.value)
    assert "'none'" in worker_msg
    assert "'rw'" in worker_msg


def test_worker_env_config_camel() -> None:
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "github": {"level": "rw"},
            "codeTunnel": {"autoStart": False, "tunnelName": "pvginkel-designassistant-a3efb1"},
            "preamble": {"facts": []},
            "setup": ["uv sync"],
            "controlPort": 9000,
        }
    )
    assert cfg.code_tunnel.tunnel_name == "pvginkel-designassistant-a3efb1"
    assert cfg.github.level == GithubLevel.rw
    assert cfg.model_dump(by_alias=True)["codeTunnel"]["autoStart"] is False


def _sample_runtime_state() -> RuntimeState:
    return RuntimeState(
        sessions=[
            SessionEntry(
                name="claude",
                session_id="sess-abc",
                cwd="proj",
                last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
                status=SessionRegistryStatus.running,
            ),
            SessionEntry(
                name="claude-2",
                session_id="sess-def",
                cwd="proj",
                last_activity_at=datetime(2026, 6, 19, 12, 40, 0, tzinfo=UTC),
                status=SessionRegistryStatus.was_running,
            ),
        ]
    )


def test_runtime_state_round_trips_camel_case() -> None:
    # TS-01-01
    state = _sample_runtime_state()
    wire = state.model_dump(by_alias=True)
    first = wire["sessions"][0]
    assert first["sessionId"] == "sess-abc"
    assert "lastActivityAt" in first
    assert first["status"] == "running"
    assert wire["sessions"][1]["status"] == "was-running"
    assert RuntimeState.model_validate(wire) == state


def test_runtime_state_status_rejects_unknown_value() -> None:
    # TS-01-02
    payload = {
        "sessions": [
            {
                "name": "claude",
                "sessionId": "sess-abc",
                "cwd": "proj",
                "lastActivityAt": "2026-06-19T12:34:56Z",
                "status": "stopped",  # not a SessionRegistryStatus member
            }
        ]
    }
    with pytest.raises(ValidationError):
        RuntimeState.model_validate(payload)


def test_runtime_state_empty_registry_is_valid() -> None:
    # TS-01-03
    state = RuntimeState.model_validate({"sessions": []})
    assert state.sessions == []


def _sample_session_view() -> SessionView:
    return SessionView(
        name="claude",
        state=SessionState.running,
        cwd="proj",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
    )


def test_session_view_round_trips_camel_case() -> None:
    # TS-02-01
    view = _sample_session_view()
    wire = view.model_dump(by_alias=True)
    assert "lastActivityAt" in wire
    assert wire["state"] == "running"
    assert SessionView.model_validate(wire) == view


def test_session_view_state_rejects_was_running() -> None:
    # TS-02-02
    payload = {
        "name": "claude",
        "state": "was-running",  # registry-only value, never a live state (D2)
        "cwd": "proj",
        "lastActivityAt": "2026-06-19T12:34:56Z",
    }
    with pytest.raises(ValidationError):
        SessionView.model_validate(payload)


def test_session_view_summary_absent_by_default() -> None:
    # TS-02-03
    view = _sample_session_view()
    assert view.summary is None
    assert view.model_dump(by_alias=True)["summary"] is None


def test_session_view_summary_round_trips_when_present() -> None:
    # TS-02-04
    view = SessionView(
        name="claude",
        state=SessionState.running,
        cwd="proj",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        summary="resume hint text",
    )
    wire = view.model_dump(by_alias=True)
    assert wire["summary"] == "resume hint text"
    assert SessionView.model_validate(wire) == view


def test_session_list_response_round_trips() -> None:
    # TS-03-01
    resp = SessionListResponse(sessions=[_sample_session_view()])
    wire = resp.model_dump(by_alias=True)
    assert "lastActivityAt" in wire["sessions"][0]
    assert SessionListResponse.model_validate(wire) == resp


def test_session_list_response_empty_is_valid() -> None:
    # TS-03-02
    resp = SessionListResponse.model_validate({"sessions": []})
    assert resp.sessions == []


def test_session_op_result_round_trips_camel_case() -> None:
    # TS-04-01
    result = SessionOpResult(
        name="claude-2",
        state=SessionState.running,
        session_id="sess-new",
    )
    wire = result.model_dump(by_alias=True)
    assert wire["sessionId"] == "sess-new"
    assert wire["state"] == "running"
    assert SessionOpResult.model_validate(wire) == result


# --- TS-01: agent.notification event + AgentNotificationData -----------------------------


def _sample_agent_notification_event() -> EventEnvelope:
    return EventEnvelope(
        id="n0t1",
        type=EventType.agent_notification,
        time=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        env_id="pvginkel-designassistant-a3efb1",
        data=AgentNotificationData(
            env_id="pvginkel-designassistant-a3efb1",
            message="build finished",
        ),
    )


def test_agent_notification_data_round_trips_camel_case() -> None:
    # TS-01-01
    data = AgentNotificationData(env_id="env-1", message="hello")
    wire = data.model_dump(by_alias=True)
    assert wire == {"envId": "env-1", "message": "hello"}
    assert AgentNotificationData.model_validate(wire) == data


def test_event_data_union_picks_agent_notification() -> None:
    # TS-01-02
    ev = _sample_agent_notification_event()
    parsed = EventEnvelope.model_validate(ev.model_dump(by_alias=True))
    assert isinstance(parsed.data, AgentNotificationData)
    assert not isinstance(parsed.data, Environment | EnvironmentDeletedData)
    assert parsed.data.message == "build finished"


def test_agent_notification_event_type_value() -> None:
    # TS-01-03
    assert EventType.agent_notification.value == "agent.notification"


def test_agent_notification_data_rejects_extra_key() -> None:
    # TS-01-04
    payload = {"envId": "env-1", "message": "hello", "repo": "pvginkel/x"}
    with pytest.raises(ValidationError):
        AgentNotificationData.model_validate(payload)


# --- TS-02: worker→controller SSE notification forward -----------------------------------


def test_agent_notification_forward_notification_kind_round_trips() -> None:
    # TS-02-01
    fwd = AgentNotificationForward(
        env_id="env-1",
        kind=NotificationKind.notification,
        message="build finished",
    )
    wire = fwd.model_dump(by_alias=True)
    assert wire == {
        "envId": "env-1",
        "kind": "notification",
        "message": "build finished",
        "sessionName": None,
    }
    assert AgentNotificationForward.model_validate(wire) == fwd


def test_agent_notification_forward_clear_kind_round_trips() -> None:
    # TS-02-02
    fwd = AgentNotificationForward(
        env_id="env-1",
        kind=NotificationKind.clear,
        session_name="claude",
    )
    wire = fwd.model_dump(by_alias=True)
    assert wire == {
        "envId": "env-1",
        "kind": "clear",
        "message": None,
        "sessionName": "claude",
    }
    assert AgentNotificationForward.model_validate(wire) == fwd


def test_agent_notification_forward_rejects_unknown_kind() -> None:
    # TS-02-03
    payload = {"envId": "env-1", "kind": "reset"}
    with pytest.raises(ValidationError):
        AgentNotificationForward.model_validate(payload)


# --- TS-03: MCP tool definitions ---------------------------------------------------------


def test_tool_definitions_lists_two_named_tools() -> None:
    # TS-03-01
    defs = tool_definitions()
    assert len(defs) == 2
    assert all(isinstance(d, McpToolDefinition) for d in defs)
    by_name = {d.name: d for d in defs}
    assert set(by_name) == {"notification", "clear"}
    assert all(d.description for d in defs)


def test_notification_tool_arg_schema_carries_html_note_and_no_title() -> None:
    # TS-03-02: the derived arg schema carries NO 'title' key ANYWHERE (the root class-name
    # title AND the per-property field title are both stripped — the pydantic auto-titles
    # never leak into the Claude-facing artifact), while the message description is kept.
    notification = {d.name: d for d in tool_definitions()}["notification"]
    schema = notification.argument_schema
    assert "title" not in schema
    message = schema["properties"]["message"]
    assert "title" not in message
    assert message["type"] == "string"
    assert "message" in schema["required"]
    assert "Telegram HTML-style markup may be used" in message["description"]


def test_clear_tool_arg_schema_is_empty_closed_object() -> None:
    # TS-03-03
    clear = {d.name: d for d in tool_definitions()}["clear"]
    schema = clear.argument_schema
    assert schema == {"type": "object", "properties": {}, "additionalProperties": False}
