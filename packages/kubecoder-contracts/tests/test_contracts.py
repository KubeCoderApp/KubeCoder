"""Round-trip tests for the shared wire models: camelCase JSON ↔ snake_case fields,
the event-data union, manifest parsing, and the worker input contract.
"""

from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_contracts import (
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
    ServiceSelector,
    Storage,
    WorkerEnvConfig,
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
