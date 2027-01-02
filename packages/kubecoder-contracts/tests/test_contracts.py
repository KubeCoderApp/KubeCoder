"""Round-trip tests for the shared wire models: camelCase JSON ↔ snake_case fields, the fleet
stream's frame payloads, manifest parsing, and the worker input contract.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kubecoder_contracts import (
    ENV_WAIT_OUTCOME_HEADER,
    HTTPS_PORTS,
    PLATFORM_ENV_NAMES,
    PLATFORM_ENV_PREFIX,
    RESERVED_PORTS,
    AgentNotification,
    AgentNotificationForward,
    Capabilities,
    CapacityEnvironment,
    CapacityExemptCapability,
    CapacityView,
    CatalogPortView,
    CatalogServiceView,
    CatalogToolchainView,
    CatalogView,
    CheckManifestRequest,
    CodeTunnelCapability,
    ComposedImage,
    CreateEnvironmentRequest,
    CreateEnvironmentTimerRequest,
    CreatePromptRunRequest,
    CreateTimerRequest,
    DeadWeightCopy,
    DeadWeightKind,
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    EditorState,
    EditorStatus,
    EditorToken,
    Endpoints,
    EnvActivity,
    Environment,
    EnvironmentGone,
    EnvironmentListResponse,
    EnvironmentSessions,
    EnvIssue,
    EnvMode,
    EnvStatus,
    EnvWaitOutcome,
    ExposedPort,
    ExtraRepo,
    FleetAdminCapability,
    GithubCapability,
    GithubLevel,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    HeadlessStatus,
    HeldCertificate,
    HttpsCertificate,
    HttpsState,
    HttpsStatus,
    ImageCarrierKind,
    ImageDrift,
    InstructionSection,
    IssueSeverity,
    ListResponse,
    LogEvent,
    Manifest,
    ManifestEnv,
    ManifestPort,
    ManifestTool,
    McpToolDefinition,
    MessageEvent,
    NotificationKind,
    NudgeExclusion,
    PendingClientEnrollment,
    PodInfo,
    Port,
    PortType,
    Preamble,
    Problem,
    ProblemType,
    ProjectCommandRequest,
    ProjectCommandResult,
    ProjectComponent,
    ProjectListResponse,
    ProjectManifest,
    ProjectView,
    PromptRunAccepted,
    PromptRunOutcome,
    RenameEnvironmentRequest,
    RepoCleanupResult,
    RepoItem,
    ResultEvent,
    RuntimeState,
    SambaCapability,
    ServiceSelector,
    ServiceStatus,
    ServiceTermination,
    SessionCwdsResponse,
    SessionEntry,
    SessionListResponse,
    SessionLogResponse,
    SessionMode,
    SessionOpResult,
    SessionRegistryStatus,
    SessionStartRequest,
    SessionState,
    SessionView,
    SetupStatus,
    SetupStep,
    SetupStepStatus,
    SshdCapability,
    SshdHostIdentity,
    SshdState,
    SshdStatus,
    StatusSnapshot,
    Storage,
    Timer,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerJudgedEnvironment,
    TimerLog,
    TimerLogRecord,
    TimerRunning,
    TimerSuccess,
    ToolchainSelector,
    TunnelState,
    TunnelStatus,
    UsageReading,
    UsageStaleReason,
    UsageWindow,
    UsageWindowName,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerHttpsPort,
    WorkerPreamble,
    WorkerService,
    WorkerSshd,
    WorkerStatus,
    is_platform_env_name,
    is_valid_env_var_name,
    is_valid_home_overlay,
    port_type_l4_protocols,
    tool_definitions,
    visible_name_key,
)


def _sample_environment() -> Environment:
    return Environment(
        env_id="pvginkel-designassistant-a3efb1",
        managed_by="pilot",
        repo="pvginkel/DesignAssistant",
        ref="develop",
        repos=[
            DeclaredRepo(
                url="https://github.com/pvginkel/DesignAssistant.git",
                dir="/work/DesignAssistant",
                shared=False,
                ref="develop",
            )
        ],
        profile="claude-dev",
        status=EnvStatus.running,
        mode=EnvMode.normal,
        capabilities=Capabilities(
            capacity_exempt=CapacityExemptCapability(enabled=False),
            code_tunnel=CodeTunnelCapability(enabled=True, auto_start=False, state="inactive"),
            editor=EditorCapability(
                state=EditorCapabilityState.running,
                address="10.42.3.17:44558",
                base_path="/code/pvginkel-designassistant-a3efb1",
                opens="/work/DesignAssistant/DesignAssistant.code-workspace",
            ),
            fleet_admin=FleetAdminCapability(enabled=False),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=True),
            sshd=SshdCapability(enabled=True, state=SshdState.running),
        ),
        endpoints=Endpoints(
            host="acme-widgets-a3efb1.envs.example.com",
            dns_name="acme-widgets-a3efb1.envs.example.com",
            load_balancer_ip="10.2.1.37",
        ),
        memory_limit="8Gi",
        setup_running=False,
        storage=Storage(env_folder="/zpool-dev/pvginkel-designassistant-a3efb1"),
        created_at=datetime(2026, 6, 16, 18, 24, 55, tzinfo=UTC),
        updated_at=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
        last_env_activity=datetime(2026, 6, 16, 18, 30, 0, tzinfo=UTC),
    )


def test_environment_serialises_camel_case() -> None:
    env = _sample_environment()
    data = env.model_dump(by_alias=True)
    assert data["envId"] == "pvginkel-designassistant-a3efb1"
    assert data["memoryLimit"] == "8Gi"
    assert data["endpoints"]["loadBalancerIP"] == "10.2.1.37"


def test_endpoints_host_and_dns_name_are_required_and_may_be_null() -> None:
    # What the env is reached at and its name are two facts, each null where there is none: an env
    # without a DNS name is reached at its address. Required rather than optional-with-default
    # (D170), so a construction that forgot one fails instead of reading as "reached at nothing".
    wire = {"host": "192.0.2.37", "dnsName": None, "loadBalancerIP": "192.0.2.37"}
    endpoints = Endpoints.model_validate(wire)
    assert endpoints.host == "192.0.2.37"
    assert endpoints.dns_name is None
    assert endpoints.model_dump(by_alias=True) == wire
    assert Endpoints.model_validate({"host": None, "dnsName": None}).host is None
    for key in ("host", "dnsName"):
        with pytest.raises(ValidationError):
            Endpoints.model_validate({k: v for k, v in wire.items() if k != key})


def test_environment_round_trips_from_camel_case() -> None:
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    again = Environment.model_validate(wire)
    assert again == env


def test_environment_last_env_activity_is_required_and_may_be_null() -> None:
    # Slice 243: always present, null when nothing is recorded yet. Required rather than
    # optional-with-default (D170), so a construction that forgot it fails instead of claiming the
    # env was never used.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True, mode="json")
    assert wire["lastEnvActivity"] == "2026-06-16T18:30:00Z"
    assert Environment.model_validate(wire) == env

    never = env.model_copy(update={"last_env_activity": None})
    assert never.model_dump(by_alias=True)["lastEnvActivity"] is None
    assert Environment.model_validate(never.model_dump(by_alias=True)) == never

    del wire["lastEnvActivity"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_environment_managed_by_is_required_and_may_be_null() -> None:
    # Slice 250: always present, null when no client manages the env. Required rather than
    # optional-with-default (D170), so a construction that forgot it fails instead of reading as
    # unmanaged.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True, mode="json")
    assert wire["managedBy"] == "pilot"
    assert Environment.model_validate(wire) == env

    unmanaged = env.model_copy(update={"managed_by": None})
    assert unmanaged.model_dump(by_alias=True)["managedBy"] is None
    assert Environment.model_validate(unmanaged.model_dump(by_alias=True)) == unmanaged

    del wire["managedBy"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_create_environment_request_managed_is_an_optional_boolean_naming_no_client() -> None:
    # Slice 250 (R2): the body asks to be managed and names nobody — the manager is the caller's
    # principal. An omitted `managed` is `false`, and the dump every client sends carries it.
    bare = CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA"})
    assert bare.managed is False
    assert bare.model_dump(by_alias=True) == {"repo": "pvginkel/DA", "managed": False, "name": None}
    assert CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA", "managed": True}).managed
    for smuggled in ({"managedBy": "pilot"}, {"client": "pilot"}):
        with pytest.raises(ValidationError):
            CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA", **smuggled})


def test_create_environment_request_name_is_an_optional_string() -> None:
    # Slice 250 (R12): absent or null is no name, and the dump every client sends carries the key.
    # The controller applies the rename's rules — the model trims and refuses nothing.
    assert CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA"}).name is None
    assert (
        CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA", "name": None}).name is None
    )
    named = CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA", "name": " Spike "})
    assert named.name == " Spike "
    assert named.model_dump(by_alias=True)["name"] == " Spike "
    with pytest.raises(ValidationError):
        CreateEnvironmentRequest.model_validate({"repo": "pvginkel/DA", "name": 7})


def test_environment_mode_is_required_and_closed() -> None:
    # The env's declared mode (D205) is a REQUIRED wire field, not an optional-with-default: the
    # controller↔bot contract is deploy-sequenced, and a default would let a snapshot claim `normal`
    # for an env nobody asked. The enum is closed at two — a third mode is a decision, not an
    # omission — and it serializes as the plain string both markdown contracts show.
    env = _sample_environment()
    assert env.model_dump(by_alias=True)["mode"] == "normal"
    assert [m.value for m in EnvMode] == ["normal", "recovery"]

    wire = env.model_dump(by_alias=True)
    del wire["mode"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)
    with pytest.raises(ValidationError):
        Environment.model_validate({**env.model_dump(by_alias=True), "mode": "degraded"})


def test_environment_repos_is_required_and_carries_the_four_keys() -> None:
    # Slice 238: the declared repos ride the record in every status, so the list is REQUIRED —
    # never optional-with-default (D170), which would let a snapshot claim an env declares nothing.
    # Each entry is exactly `{url, dir, shared, ref}`, `ref` a present null when no branch is named.
    env = _sample_environment()
    env.repos.append(
        DeclaredRepo(
            url="https://github.com/netide/Thing.git", dir="/work/libs/thing", shared=True, ref=None
        )
    )
    wire = env.model_dump(by_alias=True)
    assert wire["repos"] == [
        {
            "url": "https://github.com/pvginkel/DesignAssistant.git",
            "dir": "/work/DesignAssistant",
            "shared": False,
            "ref": "develop",
        },
        {
            "url": "https://github.com/netide/Thing.git",
            "dir": "/work/libs/thing",
            "shared": True,
            "ref": None,
        },
    ]
    assert Environment.model_validate(wire) == env

    del wire["repos"]
    with pytest.raises(ValidationError) as exc:
        Environment.model_validate(wire)
    assert [e["loc"] for e in exc.value.errors()] == [("repos",)]


def test_capabilities_wire_shape_carries_no_claude_code_block() -> None:
    # Slice 194 (R3): `claudeCode.sessionState` answered only "is the boot `claude` session
    # alive", which the session set now answers for every session (D233), so the leaf is retired —
    # and it was the block's only field, so the block went with it rather than staying behind as
    # an empty object. Every value-bearing member of the `capabilities` object is retained and
    # populated. `codeTunnel.enabled` is not the value-free flag slice 090 retired (CT-10/CT-11):
    # slice 171 made the tunnel a deployment-wide opt-in, so that boolean carries information and
    # rides the wire. Asserted on the serialized dict, not the model, so the wire shape itself is
    # what is pinned.
    env = _sample_environment()
    env.capabilities.code_tunnel.url = "https://kubecoder.home/environments/env-1/tunnel/open"
    caps = env.model_dump(by_alias=True)["capabilities"]

    assert set(caps) == {
        "capacityExempt",
        "codeTunnel",
        "editor",
        "fleetAdmin",
        "github",
        "samba",
        "sshd",
    }

    assert caps["codeTunnel"] == {
        "enabled": True,
        "autoStart": False,
        "state": "inactive",
        "url": "https://kubecoder.home/environments/env-1/tunnel/open",
    }
    assert caps["capacityExempt"] == {"enabled": False}
    assert caps["fleetAdmin"] == {"enabled": False}
    assert caps["github"] == {"level": "rw"}


def test_capabilities_rejects_a_payload_still_carrying_claude_code() -> None:
    # CT-19 (slice 090), re-aimed at the whole block: the proof the clean break happened rather
    # than the retired member being silently ignored — `CamelModel` is extra="forbid", so a
    # payload still carrying `claudeCode` is REJECTED, in either of the two shapes an old sender
    # could put on the wire.
    for stale in ({}, {"sessionState": "running"}):
        wire = _sample_environment().model_dump(by_alias=True)
        wire["capabilities"]["claudeCode"] = stale
        with pytest.raises(ValidationError) as exc:
            Environment.model_validate(wire)
        assert [e["type"] for e in exc.value.errors()] == ["extra_forbidden"]


def test_code_tunnel_capability_enabled_is_required() -> None:
    # 171: `enabled` is the deployment-wide switch, declared required with no default like its
    # siblings `samba` and `sshd` — a capabilities payload omitting it is rejected rather than
    # defaulting to a silent "the tunnel is off" (or on) nobody authored.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    del wire["capabilities"]["codeTunnel"]["enabled"]
    with pytest.raises(ValidationError) as exc:
        Environment.model_validate(wire)
    assert [e["loc"] for e in exc.value.errors()] == [("capabilities", "codeTunnel", "enabled")]


def test_environment_name_absent_is_none() -> None:
    # SC-01: the optional display name defaults to None (null when unset) and serialises as a
    # present null key (the codebase-wide present-but-null convention).
    env = _sample_environment()
    assert env.name is None
    assert env.model_dump(by_alias=True)["name"] is None


def test_environment_name_round_trips_from_camel_case() -> None:
    # SC-01: with the display name set, the wire key is `name` (to_camel maps name -> name) and
    # it round-trips camelCase both ways.
    env = _sample_environment()
    env.name = "My Env"
    wire = env.model_dump(by_alias=True)
    assert wire["name"] == "My Env"
    assert Environment.model_validate(wire) == env


def test_environment_logs_url_absent_is_none() -> None:
    # D171: the logs link is optional-with-default, so a snapshot minted by a controller with no
    # `headlampLogsUrl` configured (and every hand-written fixture) parses with it absent, and it
    # serialises as a present null key (the codebase-wide present-but-null convention).
    env = _sample_environment()
    assert env.logs_url is None
    assert env.model_dump(by_alias=True)["logsUrl"] is None
    wire = env.model_dump(by_alias=True)
    del wire["logsUrl"]
    assert Environment.model_validate(wire).logs_url is None


def test_environment_logs_url_round_trips_from_camel_case() -> None:
    # D171: the wire key is `logsUrl` (to_camel maps logs_url -> logsUrl) and it round-trips both
    # ways. The surfaced value is the CONTROLLER's own short redirect route, never the Headlamp
    # deep link it resolves to.
    env = _sample_environment()
    env.logs_url = "https://kubecoder.home/logs/pvginkel-designassistant-a3efb1"
    wire = env.model_dump(by_alias=True)
    assert wire["logsUrl"] == "https://kubecoder.home/logs/pvginkel-designassistant-a3efb1"
    assert Environment.model_validate(wire) == env


def test_samba_capability_round_trips_from_camel_case() -> None:
    # CT-01: the samba capability is a required member carrying a required `enabled` bool. The
    # wire key is the bare `samba` (to_camel is identity here — no explicit alias needed).
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    assert wire["capabilities"]["samba"] == {"enabled": True}
    assert Environment.model_validate(wire) == env

    env.capabilities.samba.enabled = False
    assert env.model_dump(by_alias=True)["capabilities"]["samba"]["enabled"] is False


def test_environment_rejects_missing_samba_capability() -> None:
    # CT-01: `samba` is REQUIRED — a capabilities block without it fails validation rather than
    # defaulting to a silent "no samba". No default anywhere on the path.
    wire = _sample_environment().model_dump(by_alias=True)
    del wire["capabilities"]["samba"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_sshd_capability_round_trips_and_is_required() -> None:
    # 170 CT-01: the sshd capability is a REQUIRED member of `capabilities`, carrying the
    # deployment-wide `enabled` plus the worker-derived `state`/`url`. A capabilities block
    # without it is rejected rather than defaulting to a silent "no transport".
    env = _sample_environment()
    env.capabilities.sshd.url = "https://kubecoder.home/environments/env-1/ssh/open"
    wire = env.model_dump(by_alias=True)
    assert wire["capabilities"]["sshd"] == {
        "enabled": True,
        "state": "running",
        "url": "https://kubecoder.home/environments/env-1/ssh/open",
    }
    assert Environment.model_validate(wire) == env

    del wire["capabilities"]["sshd"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_editor_capability_round_trips_and_is_required() -> None:
    # The editor is a required member of `capabilities`, and each of its four fields is required
    # too: a defaulted `none` or null would read as "no editor" from a construction that forgot it.
    # The absent address and folder are present nulls on the wire.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True, mode="json")
    assert wire["capabilities"]["editor"] == {
        "state": "running",
        "address": "10.42.3.17:44558",
        "basePath": "/code/pvginkel-designassistant-a3efb1",
        "opens": "/work/DesignAssistant/DesignAssistant.code-workspace",
    }
    assert Environment.model_validate(wire) == env
    resting = EditorCapability(
        state=EditorCapabilityState.none, address=None, base_path="/code/e-1", opens=None
    )
    assert resting.model_dump(by_alias=True) == {
        "state": "none",
        "address": None,
        "basePath": "/code/e-1",
        "opens": None,
    }

    for field in ("state", "address", "basePath", "opens"):
        partial = {k: v for k, v in wire["capabilities"]["editor"].items() if k != field}
        with pytest.raises(ValidationError):
            EditorCapability.model_validate(partial)
    del wire["capabilities"]["editor"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_editor_capability_state_vocabulary_is_closed() -> None:
    # The worker's three states plus `none`, the controller's word for an env whose worker status it
    # does not hold. An unknown slug — sshd's `disabled` among them — is rejected.
    assert [m.value for m in EditorCapabilityState] == ["none", "starting", "running", "failed"]
    assert {m.value for m in EditorState} < {m.value for m in EditorCapabilityState}
    with pytest.raises(ValidationError):
        EditorCapability.model_validate(
            {"state": "disabled", "address": None, "basePath": "/code/e-1", "opens": None}
        )


def test_sshd_capability_rests_at_disabled_with_no_link() -> None:
    # 170 CT-01: the resting shape a controller holding no worker status projects — `state`
    # defaults to `disabled` and `url` to a present null, so a consumer gates the Open control on
    # the state and never renders a link the redirect would 404.
    caps = SshdCapability(enabled=True)
    assert caps.state is SshdState.disabled
    assert caps.model_dump(by_alias=True) == {"enabled": True, "state": "disabled", "url": None}


def test_sshd_state_vocabulary_is_closed_and_hyphenated() -> None:
    # 170 CT-01: the five states, in order, with `awaiting-identity` spelled the way StepStatus
    # spells `in-progress` — hyphen, not TunnelState.login_required's underscore. A sixth value is
    # a decision, and an unknown slug is rejected rather than coerced.
    assert [m.value for m in SshdState] == [
        "disabled",
        "awaiting-identity",
        "starting",
        "running",
        "failed",
    ]
    with pytest.raises(ValidationError):
        SshdStatus.model_validate({"state": "login_required"})


def test_environment_issues_empty_by_default_on_the_wire() -> None:
    # 103 CT-01/CT-13: the channel is ALWAYS PRESENT on the wire — an env with no issues
    # serialises `issues` as an empty list, never null and never a dropped key, so a consumer
    # can render it unconditionally. `cleanupPending` defaults to false alongside it. Asserted
    # on the wire dict, not the model, because the wire shape is what is pinned.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    assert "issues" in wire, "issues key dropped"
    assert wire["issues"] == []
    assert wire["cleanupPending"] is False
    assert Environment.model_validate(wire) == env


def test_environment_issues_default_is_not_shared_between_instances() -> None:
    # 103 CT-01: `issues` defaults via Field(default_factory=list), so each Environment gets its
    # OWN empty list. A shared mutable default would leak one env's issues onto every other env
    # projected in the same process.
    first = _sample_environment()
    second = _sample_environment()
    first.issues.append(EnvIssue(severity=IssueSeverity.warning, title="Pod restarted"))
    assert second.issues == []


def test_environment_issues_round_trip_camel_case() -> None:
    # 103 CT-01/CT-20/CT-28: a populated channel round-trips camelCase, covering the two
    # optional-field shapes the producers actually emit — a recorded error carrying both
    # `detail` and `time`, and a re-derived warning carrying neither.
    env = _sample_environment()
    env.issues = [
        EnvIssue(
            severity=IssueSeverity.error,
            title="Bring-up failed",
            detail="image pull backoff",
            time=datetime(2026, 7, 18, 10, 0, 0, tzinfo=UTC),
        ),
        EnvIssue(
            severity=IssueSeverity.warning,
            title="Pod restarted",
            detail="OOMKilled (exit 137)",
        ),
        EnvIssue(severity=IssueSeverity.warning, title="Leftover repository copies"),
    ]
    env.cleanup_pending = True
    wire = env.model_dump(by_alias=True)
    assert wire["cleanupPending"] is True
    assert [entry["severity"] for entry in wire["issues"]] == ["error", "warning", "warning"]
    assert wire["issues"][1]["detail"] == "OOMKilled (exit 137)"
    assert wire["issues"][1]["time"] is None
    assert Environment.model_validate(wire) == env


def test_env_issue_optionals_serialise_present_but_null() -> None:
    # 103 CT-28 (D083): `detail` and `time` are present `null` keys when unset, never dropped —
    # the codebase-wide present-but-null convention, applied INSIDE an entry. Key PRESENCE is
    # what is asserted: `entry.get("detail") is None` would also pass on a dropped key and so
    # would test nothing. The empty-`issues` default means no other assertion in this slice ever
    # inspects an entry, and slice 099 files onto this signature, so it is pinned here.
    env = _sample_environment()
    env.issues = [
        EnvIssue(severity=IssueSeverity.error, title="Bring-up failed"),
        EnvIssue(severity=IssueSeverity.warning, title="Leftover repository copies"),
    ]
    wire = env.model_dump(by_alias=True)
    for entry in wire["issues"]:
        for key in ("detail", "time"):
            assert key in entry, f"{key} key dropped from an issue entry"
            assert entry[key] is None


def test_env_issue_round_trips_through_json_persistence() -> None:
    # 103 CT-01/qa_log A7: EnvIssue is NOT wire-only — the controller persists the same shape as an
    # env's stored issue list, so it must survive a plain JSON write/read as faithfully as the API
    # path. This is the only test exercising mode="json", where `time` becomes an ISO string and
    # `severity` a plain str; the other round-trips stay in python mode, where a datetime stays a
    # datetime and the conversion is never tested.
    issues = [
        EnvIssue(
            severity=IssueSeverity.error,
            title="Bring-up failed",
            detail="image pull backoff",
            time=datetime(2026, 7, 18, 10, 0, 0, tzinfo=UTC),
        ),
        EnvIssue(severity=IssueSeverity.warning, title="Leftover repository copies"),
    ]
    written = json.dumps([entry.model_dump(mode="json", by_alias=True) for entry in issues])
    persisted = json.loads(written)
    assert persisted[0]["time"] == "2026-07-18T10:00:00Z"
    assert persisted[0]["severity"] == "error"
    # the optionals survive the JSON hop as present null keys, exactly as on the API path
    for key in ("detail", "time"):
        assert key in persisted[1]
        assert persisted[1][key] is None
    assert [EnvIssue.model_validate(entry) for entry in persisted] == issues


@pytest.mark.parametrize("value", ["error", "warning"])
def test_issue_severity_accepts_the_two_levels(value: str) -> None:
    # 103 CT-02/CT-03: exactly two severities, whose demarcation is `error` = the environment
    # can't start, `warning` = everything else.
    assert IssueSeverity(value).value == value
    entry = EnvIssue.model_validate({"severity": value, "title": "t"})
    assert entry.severity is IssueSeverity(value)


@pytest.mark.parametrize("value", ["info", "debug", "critical", "Error", ""])
def test_issue_severity_rejects_everything_else(value: str) -> None:
    # 103 CT-02: the closure is deliberate. `info` is named explicitly: the operator's stated
    # reason for the two-level set is that an info level would be ignored, so its ABSENCE is a
    # decision rather than an omission for a later reader to "fix".
    with pytest.raises(ValidationError):
        EnvIssue.model_validate({"severity": value, "title": "t"})


def test_env_issue_rejects_a_machine_readable_discriminator() -> None:
    # 103 CT-20: an entry is pure prose — severity + title + optional detail + optional time.
    # There is no `kind`, no id and no discriminator to branch on, and `extra="forbid"` means
    # smuggling one in is rejected rather than silently carried.
    with pytest.raises(ValidationError):
        EnvIssue.model_validate({"severity": "warning", "title": "t", "kind": "dead-weight"})


def test_pod_info_keeps_restart_count_after_the_restart_advisory_is_retired() -> None:
    # 103 CT-06: `PodInfo.restart` is gone, but `restartCount` is NOT — it is a plain count, not an
    # advisory, so it survives the retirement alongside the rest of the pod block. 111 CT-02: the
    # reason and exit code sit beside it as FLAT scalars, defaulting to None on a clean pod.
    pod = PodInfo(phase="Running", ready=True, node_name="srvk8s4", restart_count=2)
    wire = pod.model_dump(by_alias=True)
    assert wire["restartCount"] == 2
    assert set(wire) == {
        "phase",
        "ready",
        "nodeName",
        "startedAt",
        "restartCount",
        "restartReason",
        "restartExitCode",
    }
    assert wire["restartReason"] is None and wire["restartExitCode"] is None
    assert PodInfo.model_validate(wire) == pod


def test_pod_info_carries_the_involuntary_restart_reason_as_flat_fields() -> None:
    # 111 CT-02: the WHY of an involuntary restart is a pod FACT on the pod block — camelCase on the
    # wire, round-tripping both ways. A reason with no exit code is a valid pod state (an
    # involuntary termination need not report one), so the two are independent.
    pod = PodInfo(phase="Running", ready=True, restart_count=1, restart_reason="OOMKilled")
    wire = pod.model_dump(by_alias=True)
    assert wire["restartReason"] == "OOMKilled"
    assert wire["restartExitCode"] is None
    assert PodInfo.model_validate(wire) == pod

    killed = PodInfo(
        phase="Running", ready=True, restart_count=1, restart_reason="Error", restart_exit_code=137
    )
    wire = killed.model_dump(by_alias=True)
    assert (wire["restartReason"], wire["restartExitCode"]) == ("Error", 137)
    assert PodInfo.model_validate(wire) == killed


def test_environment_serialises_present_but_null() -> None:
    # CN-02 / 103 CT-28: an Environment with unset optionals keeps those optionals as present
    # `null` keys — never dropped — matching the codebase-wide present-but-null convention (slice
    # 007 CN-01, D083). The same serialization is what the fleet stream's state frame carries, so
    # this covers the pushed path and the read alike.
    #
    # The NESTED half of that guarantee used to ride on `pod.restart`; with the advisory retired,
    # an `issues` ENTRY is the nested optional most in need of cover. So the fixture carries a
    # populated entry with `detail` and `time` deliberately unset, and both keys must survive
    # serialization inside the list element.
    env = _sample_environment()
    env.ref = None  # exercise an unset top-level optional
    env.pod = PodInfo(phase="Running", ready=True, node_name="srvk8s4", restart_count=0)
    env.issues = [EnvIssue(severity=IssueSeverity.warning, title="Pod restarted")]
    data = env.model_dump(by_alias=True)
    # top-level optionals: present keys, null values (not dropped)
    for key in ("ref", "statusReason", "setup"):
        assert key in data, f"{key} key dropped"
    assert data["ref"] is None
    assert data["statusReason"] is None
    assert data["setup"] is None
    # the retired advisories are absent from the payload entirely — not present-and-null
    for key in ("lastError", "deadWeightCopies"):
        assert key not in data, f"{key} survived on the payload"
    assert "restart" not in data["pod"]
    # the channel and its actionability flag ride alongside them
    assert data["cleanupPending"] is False
    # nested: an issue entry's own unset optionals are present-but-null INSIDE the list element
    entry = data["issues"][0]
    assert entry["severity"] == "warning"
    assert entry["title"] == "Pod restarted"
    for key in ("detail", "time"):
        assert key in entry, f"issues[0].{key} key dropped"
    assert entry["detail"] is None
    assert entry["time"] is None
    assert Environment.model_validate(data) == env


def test_environment_serialises_an_empty_issue_list_as_present() -> None:
    # 103 CT-01/CT-28: the always-present guarantee — an env with no issues serialises `issues` as a
    # present `[]`, never null and never dropped, so a stream consumer renders the channel
    # unconditionally exactly as a read consumer does.
    data = _sample_environment().model_dump(by_alias=True)
    assert data["issues"] == []
    assert data["cleanupPending"] is False


def _sample_catalog_view() -> CatalogView:
    return CatalogView(
        services=[
            CatalogServiceView(
                name="postgres",
                description="Postgres database",
                ports=[CatalogPortView(port=5432, type=PortType.tcp)],
                memory_limit="1Gi",
                mount_work=False,
            ),
        ],
        toolchains=[
            CatalogToolchainView(
                name="minio",
                description="Object storage",
                ports=[
                    CatalogPortView(port=9000, type=PortType.http),
                    CatalogPortView(port=53, type=PortType.tcp_udp),
                ],
                memory_limit="2Gi",
                home_overlays=[".minio"],
            ),
        ],
        secrets=["openai-api-key", "github-rw", "jenkins-token"],
        deployment_secrets={"jenkins-token": ["JENKINS_API_TOKEN", "JENKINS_TOKEN"]},
        profiles=["claude-dev", "claude-prd"],
    )


def _sample_capacity_view(
    *, used: str | None, env_used: str | None, cap: int | None = 5
) -> CapacityView:
    return CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory=used,
        committed_memory="72Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=cap,
        environments=[
            CapacityEnvironment(
                env_id="e-1",
                status=EnvStatus.running,
                committed_memory="9Gi",
                used_memory=env_used,
            )
        ],
    )


def test_capacity_view_serialises_camel_case() -> None:
    data = _sample_capacity_view(used="21Gi", env_used="1200Mi").model_dump(by_alias=True)
    assert data["usedMemory"] == "21Gi"
    assert data["committedMemory"] == "72Gi"
    assert data["runningEnvironments"] == 1
    assert data["maxEnvironments"] == 5
    assert data["exemptEnvironments"] == 0
    row = data["environments"][0]
    assert row["committedMemory"] == "9Gi"
    assert row["usedMemory"] == "1200Mi"


@pytest.mark.parametrize(
    "field",
    [
        "runningEnvironments",  # slice 155 R3
        "overflowEnvironments",  # slice 240
        "overflowSlots",  # slice 240
        "exemptEnvironments",  # slice 246
    ],
)
def test_capacity_admission_figures_are_required(field: str) -> None:
    # The gate's figures are what the screen renders; a default would let a producer that never
    # filled one report an empty node, no overflow or no exempt env, and the suite would stay
    # green. So none has a default anywhere on its path — never softened for the rollout skew
    # window.
    wire = _sample_capacity_view(used="21Gi", env_used=None).model_dump(by_alias=True)
    del wire[field]
    with pytest.raises(ValidationError):
        CapacityView.model_validate(wire)


def test_capacity_uncapped_node_round_trips_present_but_null() -> None:  # slice 155 R3 / D140
    # A node with no cap: null is no `nodes` entry and no default, the state the gate refuses
    # everything in — never an unlimited node — and it serialises present-but-null like the usage
    # fields (D083), while the count beside it still answers.
    view = _sample_capacity_view(used="21Gi", env_used=None, cap=None)
    wire = view.model_dump(by_alias=True)
    assert wire["maxEnvironments"] is None
    assert wire["runningEnvironments"] == 1
    assert CapacityView.model_validate(wire) == view


def test_capacity_view_round_trips_from_camel_case() -> None:
    view = _sample_capacity_view(used="21Gi", env_used="1200Mi")
    assert CapacityView.model_validate(view.model_dump(by_alias=True)) == view


def test_capacity_usage_null_round_trips_present_but_null() -> None:
    # CT-16: "no metrics" is null on the wire, distinct from a measured zero — the nullable usage
    # fields serialise present-but-null and validate back from null, on the header and the row.
    view = _sample_capacity_view(used=None, env_used=None)
    wire = view.model_dump(by_alias=True)
    assert wire["usedMemory"] is None
    assert wire["environments"][0]["usedMemory"] is None
    again = CapacityView.model_validate(wire)
    assert again.used_memory is None
    assert again.environments[0].used_memory is None
    assert again == view


def test_capacity_view_rejects_the_removed_fields() -> None:
    # The clean break (R8): extra=forbid makes a payload still carrying the old shape a
    # validation error, so both sides of the wire must move together.
    with pytest.raises(ValidationError):
        CapacityView.model_validate(
            {
                "node": "srvk8s4",
                "allocatableMemory": "60Gi",
                "committedMemory": "72Gi",
                "runningEnvironments": 0,
                "overflowEnvironments": 0,
                "exemptEnvironments": 0,
                "overflowSlots": 0,
                "runningTotalMemory": "56Gi",
                "environments": [],
            }
        )
    with pytest.raises(ValidationError):
        CapacityEnvironment.model_validate(
            # Every required field present, so `memoryLimit` is the only thing left to reject.
            {
                "envId": "e-1",
                "status": "running",
                "committedMemory": "8Gi",
                "memoryLimit": "8Gi",
            }
        )


def test_catalog_view_serialises_camel_case() -> None:
    catalog = _sample_catalog_view()
    data = catalog.model_dump(by_alias=True)
    assert data["services"][0]["name"] == "postgres"
    assert data["services"][0]["ports"][0]["type"] == "tcp"
    assert data["toolchains"][0]["name"] == "minio"
    assert data["secrets"] == ["openai-api-key", "github-rw", "jenkins-token"]
    assert data["deploymentSecrets"] == {"jenkins-token": ["JENKINS_API_TOKEN", "JENKINS_TOKEN"]}
    assert data["profiles"] == ["claude-dev", "claude-prd"]


def test_catalog_view_defaults_its_deployment_secrets_to_an_empty_map() -> None:
    # A deployment declaring no deployment-wide secret — or an unusable catalog — serialises the
    # marker as a present `{}`, so a consumer renders the field unconditionally.
    bare = CatalogView()
    assert bare.model_dump(by_alias=True)["deploymentSecrets"] == {}


def test_catalog_view_round_trips_from_camel_case() -> None:
    catalog = _sample_catalog_view()
    wire = catalog.model_dump(by_alias=True)
    again = CatalogView.model_validate(wire)
    assert again == catalog


def test_catalog_service_view_round_trips_from_camel_case() -> None:
    service = CatalogServiceView(
        name="postgres",
        description="Postgres database",
        ports=[CatalogPortView(port=5432, type=PortType.tcp)],
        memory_limit="1Gi",
        mount_work=True,
    )
    wire = service.model_dump(by_alias=True)
    assert wire["memoryLimit"] == "1Gi"
    assert wire["mountWork"] is True
    assert CatalogServiceView.model_validate(wire) == service


def test_catalog_service_view_requires_mount_work() -> None:
    # The controller always knows whether a service mounts /work, so the view never omits it.
    with pytest.raises(ValidationError):
        CatalogServiceView.model_validate(
            {"name": "postgres", "description": "Postgres database", "memoryLimit": "1Gi"}
        )


def test_catalog_service_view_requires_a_memory_limit() -> None:
    # The ceiling is never absent — a service container without one refuses controller startup, so
    # the view models it as required, as a toolchain's is.
    with pytest.raises(ValidationError):
        CatalogServiceView.model_validate(
            {"name": "postgres", "description": "Postgres database", "mountWork": False}
        )


def test_catalog_toolchain_view_round_trips_from_camel_case() -> None:
    toolchain = CatalogToolchainView(
        name="minio",
        description="Object storage",
        ports=[CatalogPortView(port=9000, type=PortType.http)],
        memory_limit="2Gi",
        home_overlays=[".espressif", ".cargo"],
    )
    wire = toolchain.model_dump(by_alias=True)
    assert wire["memoryLimit"] == "2Gi"
    assert wire["homeOverlays"] == [".espressif", ".cargo"]
    assert CatalogToolchainView.model_validate(wire) == toolchain


def test_catalog_toolchain_view_requires_a_memory_limit_and_defaults_its_overlays() -> None:
    # The ceiling is never absent — a toolchain container without one refuses controller startup,
    # so the view models it as required rather than optional. An overlay-less toolchain still
    # serialises `homeOverlays` as a present `[]`, so a consumer renders the field unconditionally.
    with pytest.raises(ValidationError):
        CatalogToolchainView.model_validate({"name": "go", "description": "The Go toolchain."})
    bare = CatalogToolchainView(name="go", description="The Go toolchain.", memory_limit="1Gi")
    assert bare.model_dump(by_alias=True)["homeOverlays"] == []


def test_catalog_service_view_carries_its_ceiling_and_no_home_overlays() -> None:
    # A service carries its sidecar's ceiling, as a toolchain does, and no home overlays — it
    # declares none at all. The view rejects the overlays rather than accepting them.
    service = CatalogServiceView(
        name="postgres", description="Postgres database", memory_limit="1Gi", mount_work=False
    )
    assert set(service.model_dump(by_alias=True)) == {
        "name",
        "description",
        "ports",
        "memoryLimit",
        "mountWork",
    }
    with pytest.raises(ValidationError):
        CatalogServiceView.model_validate(
            {
                "name": "postgres",
                "description": "Postgres database",
                "memoryLimit": "1Gi",
                "mountWork": False,
                "homeOverlays": [".cache"],
            }
        )


def test_catalog_port_view_round_trips_the_full_port_type_domain() -> None:
    # PortType has FIVE members, not the two (tcp/http) the chart happens to use today;
    # tcp_udp's wire value is the slug WITH the slash (`tcp/udp`), not the member name.
    for port_type in PortType:
        port = CatalogPortView(port=1234, type=port_type)
        wire = port.model_dump(by_alias=True)
        assert wire["type"] == port_type.value
        assert CatalogPortView.model_validate(wire) == port
    assert CatalogPortView(port=53, type=PortType.tcp_udp).model_dump(by_alias=True)["type"] == (
        "tcp/udp"
    )


def test_catalog_view_serialises_as_a_plain_object_not_a_list_envelope() -> None:
    # api/README.md's `{items:[…]}` envelope is for LIST endpoints; /catalog composes four
    # lists and a map, so — like CapacityView — it round-trips as a plain object with exactly these
    # five keys, not the ListResponse envelope.
    catalog = _sample_catalog_view()
    data = catalog.model_dump(by_alias=True)
    assert set(data.keys()) == {
        "services",
        "toolchains",
        "secrets",
        "deploymentSecrets",
        "profiles",
    }


def test_manifest_parses_mixed_service_forms() -> None:
    raw = {
        "profile": "claude-dev",
        "ref": "develop",
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["postgres", {"use": "minio", "expose": [9000]}],
        "secrets": {"OPENAI_API_KEY": "openai-api-key"},
        "packages": ["openjdk-8-jdk", "jq"],
        "setup": ["uv sync"],
        "preamble": {"instructions": "The web app serves on :5000."},
        "ports": [{"name": "web", "port": 5000, "type": "http"}],
    }
    manifest = Manifest.model_validate(raw)
    assert manifest.preamble.instructions == "The web app serves on :5000."
    assert manifest.cwd == "DesignAssistant"
    assert manifest.capabilities.github == GithubLevel.rw
    assert manifest.services[0] == "postgres"
    assert isinstance(manifest.services[1], ServiceSelector)
    assert manifest.services[1].expose == [9000]
    assert manifest.secrets["OPENAI_API_KEY"] == "openai-api-key"
    assert manifest.packages == ["openjdk-8-jdk", "jq"]
    assert manifest.setup == ["uv sync"]
    assert manifest.model_dump(by_alias=True)["packages"] == ["openjdk-8-jdk", "jq"]


def test_manifest_packages_default_empty() -> None:
    # TS-01-02: a manifest without `packages` defaults to an empty list.
    manifest = Manifest.model_validate({"profile": "claude-dev"})
    assert manifest.packages == []


def test_manifest_rejects_unknown_key() -> None:
    # TS-01-04: extra="forbid" is preserved after adding `packages`.
    with pytest.raises(ValidationError):
        Manifest.model_validate({"profile": "claude-dev", "packagesz": []})


# --- tool sidecars (slice 016, D078) -----------------------------------------------------


def test_manifest_tool_full_entry_parses() -> None:
    # A full tools entry (every field set) parses.
    raw = {
        "tools": [
            {
                "name": "esp-idf",
                "image": "registry:5000/esp-idf:5.2",
                "workingDir": "/work",
                "env": [{"name": "IDF_TARGET", "value": "esp32"}],
                "resources": {
                    "requests": {"cpu": "250m", "memory": "512Mi"},
                    "limits": {"cpu": "2", "memory": "2Gi"},
                },
            }
        ]
    }
    manifest = Manifest.model_validate(raw)
    tool = manifest.tools[0]
    assert tool.name == "esp-idf"
    assert tool.image == "registry:5000/esp-idf:5.2"
    assert tool.working_dir == "/work"
    assert tool.env[0].name == "IDF_TARGET"
    assert tool.env[0].value == "esp32"
    assert tool.resources["limits"]["memory"] == "2Gi"


def test_manifest_tool_minimal_entry_parses() -> None:
    # CN-02/C3: name/image/resources is the whole required set; env and workingDir default absent.
    tool = ManifestTool.model_validate(
        {"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"limits": {"memory": "2Gi"}}}
    )
    assert tool.env == []
    assert tool.working_dir is None


@pytest.mark.parametrize("key,value", [("command", ["cat"]), ("args", ["-l"]), ("tty", True)])
def test_manifest_tool_rejects_the_retired_keep_alive_keys(key: str, value: object) -> None:
    # Slice 125: the container command is the controller's (the exec daemon), so an author who
    # still declares a keep-alive gets a manifest validation error — never a silently ignored key.
    with pytest.raises(ValidationError, match=key):
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "resources": {"limits": {"memory": "2Gi"}},
                key: value,
            }
        )


def test_manifest_tool_working_dir_round_trips() -> None:
    # workingDir (multi-word) round-trips to working_dir.
    tool = ManifestTool.model_validate(
        {
            "name": "esp-idf",
            "image": "esp-idf:5.2",
            "workingDir": "/work/firmware",
            "resources": {"limits": {"memory": "2Gi"}},
        }
    )
    assert tool.working_dir == "/work/firmware"
    wire = tool.model_dump(by_alias=True)
    assert wire["workingDir"] == "/work/firmware"
    assert "working_dir" not in wire
    assert ManifestTool.model_validate(wire) == tool


def test_manifest_tool_rejects_missing_memory_limit() -> None:
    # CN-04/C2: a tool whose resources lack limits.memory is rejected, naming the tool.
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"requests": {"cpu": "1"}}}
        )
    msg = str(exc.value)
    assert "esp-idf" in msg
    assert "limits.memory" in msg


def test_manifest_tool_rejects_empty_memory_limit() -> None:
    # CN-04/C2: presence + non-empty — an empty memory string is rejected.
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"limits": {"memory": ""}}}
        )
    assert "limits.memory" in str(exc.value)


def test_manifest_tool_rejects_blank_memory_limit() -> None:
    # CN-04/C2: a whitespace-only memory string is rejected too, naming the tool.
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"limits": {"memory": "   "}}}
        )
    msg = str(exc.value)
    assert "esp-idf" in msg
    assert "limits.memory" in msg


def test_manifest_tool_missing_memory_names_tool_through_manifest() -> None:
    # CN-04/C2: validated as part of a full Manifest, the per-tool name survives in the error.
    raw = {"tools": [{"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"requests": {}}}]}
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "esp-idf" in str(exc.value)


def test_manifest_tool_accepts_snake_case_working_dir() -> None:
    # populate_by_name: the snake_case key `working_dir` is accepted alongside `workingDir`.
    tool = ManifestTool.model_validate(
        {
            "name": "esp-idf",
            "image": "esp-idf:5.2",
            "working_dir": "/work/firmware",
            "resources": {"limits": {"memory": "2Gi"}},
        }
    )
    assert tool.working_dir == "/work/firmware"


def test_manifest_tool_accepts_max_length_name() -> None:
    # CN-05: a 63-char name (max-length RFC 1123 DNS label) is accepted; 64 is rejected.
    name = "a" * 63
    tool = ManifestTool.model_validate(
        {"name": name, "image": "esp-idf:5.2", "resources": {"limits": {"memory": "2Gi"}}}
    )
    assert tool.name == name


@pytest.mark.parametrize("bad_name", ["ESP-IDF", "-esp-idf", "esp_idf", "a" * 64])
def test_manifest_tool_rejects_invalid_name(bad_name: str) -> None:
    # CN-05: name must be a valid RFC 1123 DNS label.
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {"name": bad_name, "image": "esp-idf:5.2", "resources": {"limits": {"memory": "2Gi"}}}
        )
    assert bad_name in str(exc.value)


def test_manifest_rejects_duplicate_tool_name() -> None:
    # CN-06: tool names are unique among tools.
    raw = {
        "tools": [
            {"name": "esp-idf", "image": "a", "resources": {"limits": {"memory": "1Gi"}}},
            {"name": "esp-idf", "image": "b", "resources": {"limits": {"memory": "1Gi"}}},
        ]
    }
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "esp-idf" in str(exc.value)


def test_manifest_rejects_tool_name_colliding_with_bare_service() -> None:
    # CN-06: a tool name equal to a bare-string service name is rejected.
    raw = {
        "services": ["postgres"],
        "tools": [{"name": "postgres", "image": "a", "resources": {"limits": {"memory": "1Gi"}}}],
    }
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "postgres" in str(exc.value)


def test_manifest_rejects_tool_name_colliding_with_selector_service() -> None:
    # CN-06: a tool name equal to a ServiceSelector.use is rejected.
    raw = {
        "services": [{"use": "minio", "expose": [9000]}],
        "tools": [{"name": "minio", "image": "a", "resources": {"limits": {"memory": "1Gi"}}}],
    }
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "minio" in str(exc.value)


def test_manifest_tool_rejects_value_from_env() -> None:
    # CN-07: a valueFrom-style env entry is rejected as an unknown key (no secret refs).
    with pytest.raises(ValidationError):
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "env": [
                    {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}
                ],
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )


def test_manifest_tool_rejects_unknown_key() -> None:
    # CN-08: extra="forbid" rejects an unknown tool key.
    with pytest.raises(ValidationError):
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "privileged": True,
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )


# --- tool-sidecar parity fields: activationWrapper + shmSize (slice 055 / D-S3) --------


def test_manifest_tool_parity_fields_default_absent() -> None:
    # Both new fields are optional and default to None; an existing tool that sets neither
    # parses as before and serialises with no new keys (exclude_none drops the absent fields).
    tool = ManifestTool.model_validate(
        {"name": "esp-idf", "image": "esp-idf:5.2", "resources": {"limits": {"memory": "2Gi"}}}
    )
    assert tool.activation_wrapper is None
    assert tool.shm_size is None
    wire = tool.model_dump(by_alias=True, exclude_none=True)
    assert "activationWrapper" not in wire
    assert "shmSize" not in wire


def test_manifest_tool_parity_fields_round_trip_by_alias() -> None:
    # Both multi-word camelCase keys round-trip to their snake_case fields (cf. workingDir).
    tool = ManifestTool.model_validate(
        {
            "name": "esp-idf",
            "image": "esp-idf:5.2",
            "activationWrapper": ["/opt/esp/entrypoint.sh"],
            "shmSize": "512Mi",
            "resources": {"limits": {"memory": "2Gi"}},
        }
    )
    assert tool.activation_wrapper == ["/opt/esp/entrypoint.sh"]
    assert tool.shm_size == "512Mi"
    wire = tool.model_dump(by_alias=True)
    assert wire["activationWrapper"] == ["/opt/esp/entrypoint.sh"]
    assert wire["shmSize"] == "512Mi"
    assert "activation_wrapper" not in wire
    assert "shm_size" not in wire
    assert ManifestTool.model_validate(wire) == tool


def test_manifest_tool_parity_fields_accept_snake_case() -> None:
    # populate_by_name: the snake_case keys are accepted alongside the camelCase aliases.
    tool = ManifestTool.model_validate(
        {
            "name": "esp-idf",
            "image": "esp-idf:5.2",
            "activation_wrapper": ["/opt/esp/entrypoint.sh", "--"],
            "shm_size": "134217728",
            "resources": {"limits": {"memory": "2Gi"}},
        }
    )
    assert tool.activation_wrapper == ["/opt/esp/entrypoint.sh", "--"]
    assert tool.shm_size == "134217728"


@pytest.mark.parametrize(
    "shm_size", ["512Mi", "1Gi", "2G", "4Ti", "134217728", "1k", "1.5Gi", "0.5Gi"]
)
def test_manifest_tool_accepts_valid_shm_size(shm_size: str) -> None:
    # A pragmatic quantity — bare bytes plus binary-SI (Ki/Mi/Gi/Ti) and decimal-SI (k/M/G/T),
    # with an optional fractional mantissa (`1.5Gi` is well-formed to k8s, so must not be rejected).
    tool = ManifestTool.model_validate(
        {
            "name": "esp-idf",
            "image": "esp-idf:5.2",
            "shmSize": shm_size,
            "resources": {"limits": {"memory": "2Gi"}},
        }
    )
    assert tool.shm_size == shm_size


@pytest.mark.parametrize(
    "bad_shm", ["", "  ", "512MB", "1.Gi", ".5Gi", "Gi", "-1", "abc", "512 Mi"]
)
def test_manifest_tool_rejects_malformed_shm_size(bad_shm: str) -> None:
    # A malformed quantity fails at parse (naming the tool + the offending value), not at
    # pod admission.
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "shmSize": bad_shm,
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )
    msg = str(exc.value)
    assert "esp-idf" in msg
    assert "shmSize" in msg


@pytest.mark.parametrize("zero_shm", ["0", "0Mi", "0Gi", "0.0", "0.0Mi"])
def test_manifest_tool_rejects_non_positive_shm_size(zero_shm: str) -> None:
    # A 0-byte /dev/shm is meaningless — a well-formed but non-positive quantity is rejected
    # (the float positivity guard also catches a fractional zero like `0.0Mi`).
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "shmSize": zero_shm,
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )
    assert "shmSize" in str(exc.value)


def test_manifest_tool_rejects_empty_activation_wrapper() -> None:
    # A set-but-empty wrapper list is a manifest error, not a synonym for absent (= None).
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "activationWrapper": [],
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )
    msg = str(exc.value)
    assert "esp-idf" in msg
    assert "activationWrapper" in msg


@pytest.mark.parametrize("bad_wrapper", [["   "], [""], ["  ", "idf.py"]])
def test_manifest_tool_rejects_blank_activation_wrapper_argv0(bad_wrapper: list[str]) -> None:
    # A blank/whitespace-only argv[0] is rejected (the executable path must be non-blank).
    with pytest.raises(ValidationError) as exc:
        ManifestTool.model_validate(
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "activationWrapper": bad_wrapper,
                "resources": {"limits": {"memory": "2Gi"}},
            }
        )
    assert "activationWrapper" in str(exc.value)


def test_manifest_tools_default_empty() -> None:
    # A manifest without `tools` defaults to an empty list.
    manifest = Manifest.model_validate({"profile": "claude-dev"})
    assert manifest.tools == []


# --- preamble + tool `instructions` (slice 077, D147) ------------------------------------


def test_manifest_preamble_instructions_round_trips() -> None:
    # SC-01: preamble carries a single free-text `instructions` (single-word authoring key, no
    # alias) that round-trips through a by-alias dump.
    manifest = Manifest.model_validate(
        {"profile": "claude-dev", "preamble": {"instructions": "web serves on :5000"}}
    )
    assert manifest.preamble.instructions == "web serves on :5000"
    assert manifest.model_dump(by_alias=True)["preamble"] == {"instructions": "web serves on :5000"}


def test_manifest_preamble_instructions_default_empty() -> None:
    # SC-01: a manifest without `preamble` (or without `instructions`) defaults to empty text.
    assert Manifest.model_validate({"profile": "claude-dev"}).preamble.instructions == ""
    assert Preamble.model_validate({}).instructions == ""


def test_manifest_rejects_retired_code_tunnel_block() -> None:
    # Slice 171: the tunnel is configured deployment-wide only, so the repo-authored `codeTunnel:`
    # block is gone — under extra="forbid" a repo still carrying one fails manifest parse rather
    # than having the key silently ignored (the intended breaking change).
    with pytest.raises(ValidationError):
        Manifest.model_validate({"profile": "claude-dev", "codeTunnel": {"autoStart": True}})


def test_manifest_preamble_rejects_retired_facts_key() -> None:
    # SC-01: the retired `facts` key is now an unknown key under extra="forbid" — a manifest still
    # carrying `preamble.facts` must fail validation (the intended breaking change).
    with pytest.raises(ValidationError):
        Manifest.model_validate(
            {"profile": "claude-dev", "preamble": {"facts": ["web serves on :5000"]}}
        )
    with pytest.raises(ValidationError):
        Preamble.model_validate({"facts": ["web serves on :5000"]})


def test_manifest_tool_instructions_round_trips() -> None:
    # SC-02: an inline ManifestTool carries its own free-text `instructions` (no catalog entry to
    # inherit from); it parses and round-trips.
    raw = {
        "tools": [
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "resources": {"limits": {"memory": "2Gi"}},
                "instructions": "flash with idf.py flash",
            }
        ]
    }
    manifest = Manifest.model_validate(raw)
    tool = manifest.tools[0]
    assert isinstance(tool, ManifestTool)
    assert tool.instructions == "flash with idf.py flash"
    assert Manifest.model_validate(manifest.model_dump(by_alias=True)) == manifest


def test_manifest_tool_instructions_default_empty() -> None:
    # SC-02: a tool without `instructions` defaults to empty text.
    raw = {"tools": [{"name": "esp-idf", "image": "a", "resources": {"limits": {"memory": "1Gi"}}}]}
    manifest = Manifest.model_validate(raw)
    assert isinstance(manifest.tools[0], ManifestTool)
    assert manifest.tools[0].instructions == ""


def test_manifest_service_selector_rejects_instructions_key() -> None:
    # SC-03: the per-repo ServiceSelector gets NO `instructions` field (no per-repo override) —
    # extra="forbid" continues to reject an `instructions` key on a selector.
    with pytest.raises(ValidationError):
        ServiceSelector.model_validate({"use": "postgres", "instructions": "nope"})
    with pytest.raises(ValidationError):
        Manifest.model_validate({"services": [{"use": "postgres", "instructions": "nope"}]})


def test_manifest_toolchain_selector_rejects_instructions_key() -> None:
    # SC-03: the per-repo ToolchainSelector likewise rejects an `instructions` key.
    with pytest.raises(ValidationError):
        ToolchainSelector.model_validate({"use": "rust", "instructions": "nope"})
    with pytest.raises(ValidationError):
        Manifest.model_validate({"tools": [{"use": "rust", "instructions": "nope"}]})


# --- toolchain selector form (slice 054) -------------------------------------------------


def test_manifest_parses_mixed_tool_forms() -> None:
    # Task 1/Task 3: a `tools` list mixing an inline ManifestTool and a {use, expose}
    # ToolchainSelector round-trips camelCase JSON <-> snake_case fields (cf. the services union).
    raw = {
        "tools": [
            {
                "name": "esp-idf",
                "image": "esp-idf:5.2",
                "resources": {"limits": {"memory": "2Gi"}},
            },
            {"use": "rust", "expose": [8080]},
        ]
    }
    manifest = Manifest.model_validate(raw)
    assert isinstance(manifest.tools[0], ManifestTool)
    assert manifest.tools[0].name == "esp-idf"
    assert isinstance(manifest.tools[1], ToolchainSelector)
    assert manifest.tools[1].use == "rust"
    assert manifest.tools[1].expose == [8080]
    # round-trip: re-validate the by-alias dump back to an equal model
    wire = manifest.model_dump(by_alias=True)
    assert Manifest.model_validate(wire) == manifest


def test_manifest_toolchain_selector_expose_default_empty() -> None:
    # Task 3: a {use: ...} selector with no `expose` defaults to an empty list.
    manifest = Manifest.model_validate({"tools": [{"use": "rust"}]})
    selector = manifest.tools[0]
    assert isinstance(selector, ToolchainSelector)
    assert selector.use == "rust"
    assert selector.expose == []


def test_manifest_toolchain_selector_dict_parses_as_selector() -> None:
    # Task 1/Task 3: discrimination is decisive — a {use, expose} dict parses as a
    # ToolchainSelector, never as a ManifestTool.
    manifest = Manifest.model_validate({"tools": [{"use": "rust", "expose": [8080]}]})
    assert isinstance(manifest.tools[0], ToolchainSelector)
    assert not isinstance(manifest.tools[0], ManifestTool)


def test_manifest_toolchain_selector_resources_default_none_and_parse() -> None:
    # KC-120: `resources` is optional on a selector — absent keeps None (the catalog's block), and
    # a set block parses as a selector, not as an inline tool, and round-trips.
    assert Manifest.model_validate({"tools": [{"use": "rust"}]}).tools[0].resources is None
    raw = {"tools": [{"use": "rust", "resources": {"limits": {"memory": "8Gi"}}}]}
    manifest = Manifest.model_validate(raw)
    selector = manifest.tools[0]
    assert isinstance(selector, ToolchainSelector)
    assert selector.resources == {"limits": {"memory": "8Gi"}}
    assert Manifest.model_validate(manifest.model_dump(by_alias=True)) == manifest


@pytest.mark.parametrize(
    "resources",
    [{}, {"limits": {"cpu": "2"}}, {"limits": {"memory": " "}}, {"requests": {"memory": "1Gi"}}],
)
def test_manifest_toolchain_selector_resources_requires_memory_limit(
    resources: dict[str, object],
) -> None:
    # KC-120: a selector that sets `resources` must carry limits.memory, as an inline tool must.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"tools": [{"use": "rust", "resources": resources}]})
    msg = str(exc.value)
    assert "toolchain 'rust'" in msg
    assert "limits.memory" in msg


def test_manifest_service_selector_resources_default_none_and_parse() -> None:
    # Slice 252: `resources` is optional on a service selector, as on a toolchain selector — absent
    # keeps None (the catalog's block); a set block parses, with or without `expose`, and
    # round-trips. A bare-string entry stays a string.
    bare = Manifest.model_validate({"services": [{"use": "postgres"}]}).services[0]
    assert isinstance(bare, ServiceSelector)
    assert bare.resources is None
    raw = {
        "services": [
            "minio",
            {"use": "postgres", "resources": {"limits": {"memory": "4Gi"}}},
        ]
    }
    manifest = Manifest.model_validate(raw)
    assert manifest.services[0] == "minio"
    selector = manifest.services[1]
    assert isinstance(selector, ServiceSelector)
    assert selector.resources == {"limits": {"memory": "4Gi"}}
    assert selector.expose == []
    assert Manifest.model_validate(manifest.model_dump(by_alias=True)) == manifest


@pytest.mark.parametrize(
    "resources",
    [{}, {"limits": {"cpu": "2"}}, {"limits": {"memory": " "}}, {"requests": {"memory": "1Gi"}}],
)
def test_manifest_service_selector_resources_requires_memory_limit(
    resources: dict[str, object],
) -> None:
    # Slice 252: a service selector that sets `resources` must carry limits.memory, the rule a
    # toolchain selector's carries, the error naming the service.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"services": [{"use": "postgres", "resources": resources}]})
    msg = str(exc.value)
    assert "service 'postgres'" in msg
    assert "limits.memory" in msg


def test_manifest_inline_dict_parses_as_tool() -> None:
    # Task 1/Task 3: discrimination is decisive — an inline {name, image, resources} dict parses
    # as a ManifestTool, never as a ToolchainSelector.
    raw = {"tools": [{"name": "esp-idf", "image": "a", "resources": {"limits": {"memory": "1Gi"}}}]}
    manifest = Manifest.model_validate(raw)
    assert isinstance(manifest.tools[0], ManifestTool)
    assert not isinstance(manifest.tools[0], ToolchainSelector)


@pytest.mark.parametrize(
    "bad_entry",
    [
        # mixes both shapes: `use` is forbidden on ManifestTool, `image` forbidden on selector
        {"use": "rust", "image": "a"},
        {},  # neither shape: no `use`, no `name`/`image`/`resources`
    ],
)
def test_manifest_tools_rejects_ambiguous_entry(bad_entry: dict[str, object]) -> None:
    # Task 1/Task 3: extra="forbid" + each model's required fields keep the union unambiguous —
    # an entry that is neither a valid ManifestTool nor a valid ToolchainSelector is rejected.
    with pytest.raises(ValidationError):
        Manifest.model_validate({"tools": [bad_entry]})


def test_manifest_rejects_duplicate_selector_use() -> None:
    # Task 2/Task 3: a duplicate effective name across two selectors is rejected.
    raw = {"tools": [{"use": "rust"}, {"use": "rust", "expose": [8080]}]}
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "duplicate tool name" in str(exc.value)
    assert "rust" in str(exc.value)


def test_manifest_rejects_selector_use_duplicating_inline_tool() -> None:
    # Task 2/Task 3: a selector `use` duplicating an inline tool `name` is rejected.
    raw = {
        "tools": [
            {"name": "rust", "image": "a", "resources": {"limits": {"memory": "1Gi"}}},
            {"use": "rust"},
        ]
    }
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "duplicate tool name" in str(exc.value)
    assert "rust" in str(exc.value)


def test_manifest_rejects_selector_use_colliding_with_bare_service() -> None:
    # Task 2/Task 3: a selector `use` colliding with a bare-string service name is rejected.
    raw = {"services": ["postgres"], "tools": [{"use": "postgres"}]}
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "collides with a declared service name" in str(exc.value)
    assert "postgres" in str(exc.value)


def test_manifest_rejects_selector_use_colliding_with_selector_service() -> None:
    # Task 2/Task 3: a selector `use` colliding with a ServiceSelector.use is rejected.
    raw = {"services": [{"use": "minio", "expose": [9000]}], "tools": [{"use": "minio"}]}
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "collides with a declared service name" in str(exc.value)
    assert "minio" in str(exc.value)


# --- ports: sslOffload + name validation (slice 026, D086) -------------------------------


def test_manifest_port_ssl_offload_defaults_off() -> None:
    # Task 1 / C2: sslOffload defaults to off when the authoring key is absent.
    port = ManifestPort.model_validate({"name": "web", "port": 5000, "type": "http"})
    assert port.ssl_offload is False


def test_manifest_port_ssl_offload_round_trips_by_alias() -> None:
    # Task 1: the multi-word camelCase key round-trips to ssl_offload (cf. workingDir).
    port = ManifestPort.model_validate(
        {"name": "web", "port": 5000, "type": "http", "sslOffload": True}
    )
    assert port.ssl_offload is True
    wire = port.model_dump(by_alias=True)
    assert wire["sslOffload"] is True
    assert "ssl_offload" not in wire
    assert ManifestPort.model_validate(wire) == port


def test_manifest_port_ssl_offload_accepts_snake_case() -> None:
    # populate_by_name: the snake_case key `ssl_offload` is accepted alongside `sslOffload`.
    port = ManifestPort.model_validate(
        {"name": "web", "port": 5000, "type": "http", "ssl_offload": True}
    )
    assert port.ssl_offload is True


@pytest.mark.parametrize("bad_type", ["https", "tcp", "udp", "tcp/udp"])
def test_manifest_port_ssl_offload_rejected_on_non_http(bad_type: str) -> None:
    # Task 1 / C2: sslOffload: true on a non-http port is rejected, naming the port + type.
    with pytest.raises(ValidationError) as exc:
        ManifestPort.model_validate(
            {"name": "web", "port": 5000, "type": bad_type, "sslOffload": True}
        )
    msg = str(exc.value)
    assert "web" in msg
    assert "sslOffload" in msg


@pytest.mark.parametrize("ok_type", ["https", "tcp", "udp", "tcp/udp"])
def test_manifest_port_ssl_offload_false_valid_on_any_type(ok_type: str) -> None:
    # Task 1 / C2: sslOffload: false (explicit) requests nothing and is valid on any type.
    port = ManifestPort.model_validate(
        {"name": "web", "port": 5000, "type": ok_type, "sslOffload": False}
    )
    assert port.ssl_offload is False
    assert port.type == PortType(ok_type)


def test_manifest_port_ssl_offload_valid_on_http() -> None:
    # Task 1 / C2: sslOffload: true is accepted on a type: http port.
    port = ManifestPort.model_validate(
        {"name": "web", "port": 5000, "type": "http", "sslOffload": True}
    )
    assert port.ssl_offload is True
    assert port.type is PortType.http


def test_manifest_port_accepts_max_length_name() -> None:
    # Task 2: a 63-char name (max-length RFC 1123 DNS label) is accepted.
    name = "a" * 63
    port = ManifestPort.model_validate({"name": name, "port": 5000, "type": "http"})
    assert port.name == name


@pytest.mark.parametrize("bad_name", ["WEB", "-web", "web-", "a" * 64, ""])
def test_manifest_port_rejects_invalid_name(bad_name: str) -> None:
    # Task 2: every port name must be a valid RFC 1123 DNS label — reject uppercase, leading/
    # trailing hyphen, over-length (64 chars), and the empty string.
    with pytest.raises(ValidationError) as exc:
        ManifestPort.model_validate({"name": bad_name, "port": 5000, "type": "http"})
    assert "RFC 1123 DNS label" in str(exc.value)


def test_manifest_rejects_invalid_port_name_through_manifest() -> None:
    # Task 2: validated as part of a full Manifest, an invalid port name still fails.
    raw = {"ports": [{"name": "Web", "port": 5000, "type": "http"}]}
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "Web" in str(exc.value)


def test_manifest_rejects_duplicate_port_name() -> None:
    # Task 2: port names are unique within the manifest.
    raw = {
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "web", "port": 5001, "type": "http"},
        ]
    }
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(raw)
    assert "web" in str(exc.value)


def test_manifest_port_name_may_collide_with_tool_or_service() -> None:
    # Task 2 / C3: port names share a namespace ONLY with each other — a port name equal to a
    # tool (inline or selector) or service name is NOT a collision (they are separate namespaces).
    raw = {
        "services": ["postgres"],
        "tools": [
            {"name": "esp-idf", "image": "a", "resources": {"limits": {"memory": "1Gi"}}},
            {"use": "rust", "expose": [8080]},
        ],
        "ports": [
            {"name": "postgres", "port": 5432, "type": "tcp"},
            {"name": "esp-idf", "port": 5000, "type": "http"},
            {"name": "rust", "port": 8080, "type": "http"},
        ],
    }
    manifest = Manifest.model_validate(raw)
    assert [p.name for p in manifest.ports] == ["postgres", "esp-idf", "rust"]


# --- home overlays (slice 046, D096) -----------------------------------------------------


def test_manifest_home_overlays_default_empty() -> None:
    # Task 1: a manifest without `homeOverlays` defaults to an empty list.
    manifest = Manifest.model_validate({"profile": "claude-dev"})
    assert manifest.home_overlays == []


def test_manifest_home_overlays_round_trips_by_alias() -> None:
    # Task 1: the camelCase authoring key round-trips to home_overlays; leading-dot names and
    # ordering/duplicates are preserved (no trim, no dedup). The repeated ".gradle" proves the
    # contract does not deduplicate — the dedup/union with the system list is the controller's job.
    overlays = [".gradle", ".nuget", ".cache", "node_modules", ".gradle"]
    manifest = Manifest.model_validate({"homeOverlays": overlays})
    assert manifest.home_overlays == overlays
    wire = manifest.model_dump(by_alias=True)
    assert wire["homeOverlays"] == overlays
    assert "home_overlays" not in wire
    assert Manifest.model_validate(wire) == manifest


def test_manifest_home_overlays_accepts_snake_case() -> None:
    # Task 1: populate_by_name allows the snake_case key too.
    manifest = Manifest.model_validate({"home_overlays": [".gradle"]})
    assert manifest.home_overlays == [".gradle"]


@pytest.mark.parametrize(
    "bad_overlay",
    ["/etc", "foo/bar", "..", ".", "", "   "],
)
def test_manifest_home_overlays_rejects_invalid_entry(bad_overlay: str) -> None:
    # Task 2: reject absolute, path-separator, traversal/non-child ('.'/'..'), and empty/blank
    # entries — each naming the offending value, matching the _validate_tool/_validate_port style.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"homeOverlays": [bad_overlay]})
    assert repr(bad_overlay) in str(exc.value)


def test_manifest_home_overlays_accepts_backslash_name() -> None:
    # Task 2 / C3: a backslash is a legal Linux filename char — only '/' is a separator, so a
    # single component containing '\' is accepted.
    manifest = Manifest.model_validate({"homeOverlays": ["weird\\name"]})
    assert manifest.home_overlays == ["weird\\name"]


def test_manifest_home_overlays_accepts_padded_value_verbatim() -> None:
    # Task 2 / C3: "no trim" applies to content-bearing values too. A value with leading/trailing
    # whitespace around real content is ACCEPTED and stored VERBATIM (untrimmed) — distinct from
    # the empty/whitespace-only reject cases. Surrounding whitespace is a legal part of a Linux
    # filename, so the contract does not strip it (the controller, not the contract, owns any
    # normalization).
    manifest = Manifest.model_validate({"homeOverlays": [" foo "]})
    assert manifest.home_overlays == [" foo "]


@pytest.mark.parametrize("name", [".gradle", "node_modules", "weird\\name", " foo ", "..cache"])
def test_is_valid_home_overlay_accepts_single_components(name: str) -> None:
    # The shared predicate the controller's profile-level guard imports accepts exactly what the
    # manifest validator accepts.
    assert is_valid_home_overlay(name)
    assert Manifest.model_validate({"homeOverlays": [name]}).home_overlays == [name]


@pytest.mark.parametrize("name", ["/etc", "foo/bar", "..", ".", "", "   "])
def test_is_valid_home_overlay_rejects_what_the_manifest_rejects(name: str) -> None:
    assert not is_valid_home_overlay(name)
    with pytest.raises(ValidationError):
        Manifest.model_validate({"homeOverlays": [name]})


# --- manifest `env` + the platform-owned-name rule (slice 102, R2/R4) --------------------


def test_manifest_env_parses_the_operator_authoring_shape() -> None:
    # EN-01 (R2): the slice.md verbatim authoring shape — a top-level `env` list of {name, value}
    # pairs — parses into one pair. Expressed as the equivalent dict because the package has no
    # YAML dependency and its tests are pure in-memory validate/dump (cf.
    # _sample_project_manifest_raw). The YAML it stands for:
    #
    #     env:
    #       - name: KEYCLOAK_REALM
    #         value: homelab-dev
    manifest = Manifest.model_validate(
        {"env": [{"name": "KEYCLOAK_REALM", "value": "homelab-dev"}]}
    )
    assert manifest.env == [ManifestEnv(name="KEYCLOAK_REALM", value="homelab-dev")]


def test_manifest_env_defaults_empty() -> None:
    # EN-02: a manifest with no `env` key parses with an empty list — the key is purely additive,
    # so no manifest authored before this slice breaks.
    manifest = Manifest.model_validate({"profile": "claude-dev"})
    assert manifest.env == []


def test_manifest_env_round_trips() -> None:
    # EN-03: `env` is a single-word authoring key, so it needs no alias and the wire key is `env`
    # in both directions; the model round-trips through model_dump(by_alias=True). ManifestEnv has
    # no multi-word field, so its camelCase and snake_case forms are identical by construction —
    # there is no alias to diverge.
    manifest = Manifest.model_validate(
        {"env": [{"name": "KEYCLOAK_REALM", "value": "kensho-dev"}, {"name": "A_B2", "value": ""}]}
    )
    wire = manifest.model_dump(by_alias=True)
    assert wire["env"] == [
        {"name": "KEYCLOAK_REALM", "value": "kensho-dev"},
        {"name": "A_B2", "value": ""},
    ]
    assert Manifest.model_validate(wire) == manifest


def test_manifest_env_accepts_empty_value() -> None:
    # EN-04: an empty-string VALUE is a meaningful env value and is legal — unlike an empty NAME,
    # which the POSIX-shape rule rejects (EN-07).
    manifest = Manifest.model_validate({"env": [{"name": "EMPTY_BUT_SET", "value": ""}]})
    assert manifest.env[0].value == ""


def test_manifest_env_rejects_value_from() -> None:
    # EN-05: `extra="forbid"` on ManifestBase is what forbids a secret ref on this surface — the
    # same guarantee ManifestToolEnv relies on, so no explicit prohibition is needed. Secret
    # material keeps its own path via manifest.secrets -> secretKeyRef.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "env": [
                    {
                        "name": "PGPASSWORD",
                        "value": "x",
                        "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}},
                    }
                ]
            }
        )
    assert "valueFrom" in str(exc.value)


@pytest.mark.parametrize(
    "bad_name",
    [
        # the explicit unprefixed list — the third-party names D106 exempts from the prefix rule
        "HOME",
        "TZ",
        "PATH",
        "GH_TOKEN",
        "VSCODE_CLI_DATA_DIR",
        "VSCODE_CLI_USE_FILE_KEYCHAIN",
        "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT",
        # the KUBECODER_ prefix rule — current members ...
        "KUBECODER_ENVIRONMENT_ID",
        "KUBECODER_CONTROL_TOKEN",
        "KUBECODER_ENV_TOKEN",
        # ... and one minted after this test was written, which the prefix predicate covers
        # without an edit here (a list of today's members would go stale — D106).
        "KUBECODER_SOMETHING_MINTED_LATER",
    ],
)
def test_manifest_env_rejects_platform_owned_name(bad_name: str) -> None:
    # EN-06 (R4, manifest half): a platform-owned name is REFUSED, never silently discarded —
    # silent discard is the drift class this surface exists to avoid. The ValueError names the
    # offending value, so the operator sees which entry is at fault. A contracts ValidationError
    # is wrapped into ManifestInvalid by the controller's read_manifest, which surfaces as 422 on
    # a restart and, on create, brings the env up on the default manifest with this message on its
    # issues channel — so this validator is R4's manifest half in full, with no controller change.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"env": [{"name": bad_name, "value": "x"}]})
    assert repr(bad_name) in str(exc.value)


@pytest.mark.parametrize(
    "bad_name",
    ["", "   ", "MY.VAR", "MY-VAR", "2FAST", "MY VAR", "MY$VAR"],
)
def test_manifest_env_rejects_non_posix_name(bad_name: str) -> None:
    # EN-07: extends D134's validate-at-parse principle to this sibling surface — an ill-formed
    # name would otherwise fail as a late k8s API-server rejection of the pod spec instead of a
    # crisp ManifestInvalid. The pattern requires a leading letter or '_', so the empty and
    # whitespace-only cases are subsumed rather than needing a separate blank rule.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"env": [{"name": bad_name, "value": "x"}]})
    assert repr(bad_name) in str(exc.value)


def test_manifest_env_rejects_duplicate_name() -> None:
    # EN-08: a duplicate is refused rather than resolved last-one-wins, matching
    # _validate_tool_names / _validate_port_names. A silently-dropped duplicate is the same drift
    # class R4 rejects.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {"env": [{"name": "REALM", "value": "a"}, {"name": "REALM", "value": "b"}]}
        )
    assert "duplicate env name 'REALM'" in str(exc.value)


def test_manifest_env_accepts_name_merely_containing_the_prefix() -> None:
    # EN-09: the reserved rule is a PREFIX rule, not a substring rule — a name that contains
    # KUBECODER_ without starting with it is an author's own name and is accepted.
    manifest = Manifest.model_validate({"env": [{"name": "MY_KUBECODER_FLAG", "value": "1"}]})
    assert manifest.env[0].name == "MY_KUBECODER_FLAG"


def test_manifest_env_accepts_name_matching_one_of_its_own_secrets_keys() -> None:
    # EN-10: an `env` name that collides with one of the author's OWN manifest.secrets keys is
    # accepted here. Both are author-chosen names and neither is platform-owned, so the collision
    # is not this layer's business and is not a requirement of this slice.
    manifest = Manifest.model_validate(
        {
            "env": [{"name": "DB_PASSWORD", "value": "plain"}],
            "secrets": {"DB_PASSWORD": "some-catalog-name"},
        }
    )
    assert manifest.env[0].name == "DB_PASSWORD"
    assert manifest.secrets == {"DB_PASSWORD": "some-catalog-name"}


def test_is_platform_env_name_is_exact_case() -> None:
    # EN-11: environment-variable names are case-sensitive, so both the explicit-list check and
    # the prefix check are exact-case.
    assert is_platform_env_name("HOME")
    assert not is_platform_env_name("home")
    assert is_platform_env_name("KUBECODER_X")
    assert not is_platform_env_name("kubecoder_X")


def test_platform_env_names_holds_only_unprefixed_names() -> None:
    # EN-12: the rule has two parts that deliberately do not overlap — the explicit set holds only
    # the third-party names D106 exempts from the prefix rule, and every KUBECODER_* name is
    # covered by the prefix predicate instead of being enumerated (an enumeration of today's
    # members would go stale the moment a new one is minted).
    assert PLATFORM_ENV_NAMES
    assert not any(name.startswith(PLATFORM_ENV_PREFIX) for name in PLATFORM_ENV_NAMES)


@pytest.mark.parametrize(
    "name",
    ["HOME", "_", "_LEADING_UNDERSCORE", "MY_VAR", "VAR2", "a", "lowercase_is_fine"],
)
def test_is_valid_env_var_name_accepts_posix_names(name: str) -> None:
    # EN-13 (slice 102 task 02): the name-shape rule is public so BOTH authoring levels share one
    # definition — this module's `Manifest._validate_env` and the controller's profile-level
    # startup guard. A leading letter or '_', then letters, digits and '_'; case is irrelevant to
    # the shape (the platform-owned rule, which IS case-sensitive, is a separate predicate).
    assert is_valid_env_var_name(name)


@pytest.mark.parametrize(
    "name",
    ["", "   ", "MY.VAR", "MY-VAR", "2FAST", "MY VAR", "MY$VAR", "VAR\n"],
)
def test_is_valid_env_var_name_rejects_non_posix_names(name: str) -> None:
    # EN-14: the empty and whitespace-only cases are subsumed by requiring a leading character, so
    # neither caller needs a separate blank rule to keep in step. `fullmatch` (not `match`) is
    # what rejects a trailing newline — a `match` would accept "VAR\n" as a valid name.
    assert not is_valid_env_var_name(name)


def test_manifest_env_validator_uses_the_shared_name_predicate() -> None:
    # EN-15: the tie that makes the export worth having — the manifest validator and the exported
    # predicate agree, so the controller's guard rejects exactly what a manifest would. A second
    # regex copied into the controller is the drift class CT-09/CT-12 exist to prevent.
    assert not is_valid_env_var_name("MY-VAR")
    with pytest.raises(ValidationError):
        Manifest.model_validate({"env": [{"name": "MY-VAR", "value": "x"}]})
    assert is_valid_env_var_name("MY_VAR")
    assert Manifest.model_validate({"env": [{"name": "MY_VAR", "value": "x"}]}).env[0].value == "x"


def test_manifest_kube_grants_true() -> None:
    # CN-01: a grant authored true parses into the grants map and round-trips on the wire under
    # the name the deployment gave it.
    manifest = Manifest.model_validate(
        {"capabilities": {"kubeDevWrite": True, "kubePrdWrite": True}}
    )
    assert manifest.capabilities.grants == {"kubeDevWrite": True, "kubePrdWrite": True}
    wire = manifest.model_dump(by_alias=True)
    assert wire["capabilities"]["kubeDevWrite"] is True
    assert wire["capabilities"]["kubePrdWrite"] is True


def test_manifest_kube_grants_explicit_false() -> None:
    # CN-01: an explicit false forces the grant off and is carried as False — not dropped, which
    # would make it indistinguishable from an absent key.
    manifest = Manifest.model_validate(
        {"capabilities": {"kubeDevWrite": False, "kubePrdWrite": False}}
    )
    assert manifest.capabilities.grants == {"kubeDevWrite": False, "kubePrdWrite": False}


def test_manifest_kube_grants_absent_is_unstated() -> None:
    # CN-01/CN-03: an ABSENT grant is simply not in the map (inherit the deployment's default
    # for that grant) — the third state, distinguishable from explicit False.
    manifest = Manifest.model_validate({"capabilities": {"github": "rw"}})
    assert manifest.capabilities.grants == {}
    assert manifest.capabilities.github is GithubLevel.rw


def test_manifest_capabilities_accepts_any_grant_name() -> None:
    # CN-01 (slice 202): grant names are the DEPLOYMENT's — its `kubeconfigs` entries declare
    # them — so this model closes over none of them and the controller refuses an undeclared one.
    manifest = Manifest.model_validate({"capabilities": {"kubeEdgeWrite": True}})
    assert manifest.capabilities.grants == {"kubeEdgeWrite": True}


def test_manifest_capabilities_rejects_non_boolean_grant() -> None:
    # CN-01: a grant is tri-state true/false/absent, so a non-boolean value is refused rather
    # than coerced — a coerced "yes" would decide a kubeconfig projection by accident.
    with pytest.raises(ValidationError):
        Manifest.model_validate({"capabilities": {"kubeDevWrite": "yes"}})


# --- the capacity exemption (slice 246, R9) ---------------------------------------------


def test_manifest_capacity_exempt_defaults_false() -> None:
    # R9: a manifest that never heard of the key is held to the node's count, as today.
    assert Manifest.model_validate({}).capabilities.capacity_exempt is False
    assert Manifest.model_validate({"capabilities": {}}).capabilities.capacity_exempt is False


@pytest.mark.parametrize("key", ["capacityExempt", "capacity_exempt"])
def test_manifest_capacity_exempt_is_a_built_in_not_a_grant(key: str) -> None:
    # R9: a declared field beside `fleetAdmin`, so it never reaches the deployment's free-form
    # grants — under either authoring key (`populate_by_name`).
    capabilities = Manifest.model_validate({"capabilities": {key: True}}).capabilities
    assert capabilities.capacity_exempt is True
    assert capabilities.grants == {}


def test_manifest_capacity_exempt_coerces_as_fleet_admin_does() -> None:
    # Review r1 A2: a plain bool, with the same lax coercion the `fleetAdmin` built-in takes —
    # unlike a grant, which refuses a non-boolean.
    for raw, coerced in (("true", True), ("no", False), (1, True)):
        capabilities = Manifest.model_validate(
            {"capabilities": {"capacityExempt": raw, "fleetAdmin": raw}}
        ).capabilities
        assert (capabilities.capacity_exempt, capabilities.fleet_admin) == (coerced, coerced)


# --- the image-builder opt-in (slice 140, R4) -------------------------------------------


def test_manifest_image_builder_defaults_false() -> None:
    # R4: an empty manifest stays valid and declares no builder — absence is the OFF state,
    # so a repo that never heard of the key composes exactly as it does today.
    assert Manifest.model_validate({}).image_builder is False


def test_manifest_image_builder_round_trips_by_alias() -> None:
    # R4: the camelCase authoring key parses on a model that forbids extra keys and
    # re-serializes `by_alias` as `imageBuilder` — ManifestBase installs no alias generator,
    # so the alias is what makes the authored key reachable at all.
    manifest = Manifest.model_validate({"imageBuilder": True})
    assert manifest.image_builder is True
    wire = manifest.model_dump(by_alias=True)
    assert wire["imageBuilder"] is True
    assert "image_builder" not in wire


def test_manifest_rejects_misspelled_image_builder_key() -> None:
    # R4: extra="forbid" turns a typo into a located parse error rather than an environment
    # that silently comes up with no builder.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"imagebuilder": True})
    assert exc.value.errors()[0]["type"] == "extra_forbidden"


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
                "host": "acme-widgets-a3efb1.envs.example.com",
                "dnsName": "acme-widgets-a3efb1.envs.example.com",
                "memoryLimit": "9Gi",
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
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "codeTunnel": {"autoStart": False, "tunnelName": "pvginkel-designassistant-a3efb1"},
            "preamble": {"instructions": "web serves on :5000"},
            "packages": ["openjdk-8-jdk"],
            "setup": ["uv sync"],
            "controlPort": 9000,
        }
    )
    assert cfg.code_tunnel.tunnel_name == "pvginkel-designassistant-a3efb1"
    assert cfg.github.level == GithubLevel.rw
    assert cfg.packages == ["openjdk-8-jdk"]
    assert cfg.setup == ["uv sync"]
    wire = cfg.model_dump(by_alias=True)
    assert wire["codeTunnel"]["autoStart"] is False
    assert wire["packages"] == ["openjdk-8-jdk"]


def test_worker_env_config_rejects_a_payload_still_carrying_claude_code() -> None:
    # The seed's clean break: `WorkerEnvConfig` is extra=forbid, so a ConfigMap still declaring
    # `claudeCode` is REJECTED rather than parsed with the key ignored.
    with pytest.raises(ValidationError, match="claudeCode"):
        WorkerEnvConfig.model_validate(
            {
                "envId": "pvginkel-designassistant-a3efb1",
                "cwd": "DesignAssistant",
                "host": "acme-widgets-a3efb1.envs.example.com",
                "dnsName": "acme-widgets-a3efb1.envs.example.com",
                "memoryLimit": "9Gi",
                "github": {"level": "rw"},
                "claudeCode": {"autoStart": True},
            }
        )


def test_worker_env_config_packages_default_empty() -> None:
    # TS-01-02: a WorkerEnvConfig without `packages` defaults to an empty list.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "preamble": {"instructions": ""},
        }
    )
    assert cfg.packages == []


def test_worker_env_config_repo_dirs_round_trip() -> None:
    # TS-03-01: an ordered `repoDirs` list round-trips camelCase ↔ snake_case and re-serializes
    # `by_alias` back to the ordered list (primary-first ordering is a controller concern,
    # asserted structurally here).
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "repoDirs": ["DesignAssistant", "shared-lib"],
        }
    )
    assert cfg.repo_dirs == ["DesignAssistant", "shared-lib"]
    wire = cfg.model_dump(by_alias=True)
    assert wire["repoDirs"] == ["DesignAssistant", "shared-lib"]


def test_worker_env_config_repo_dirs_default_empty() -> None:
    # TS-03-02: a WorkerEnvConfig without `repoDirs` defaults to an empty list (matching
    # packages/setup) and re-serializes `repoDirs` as [].
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    assert cfg.repo_dirs == []
    assert cfg.model_dump(by_alias=True)["repoDirs"] == []


def test_worker_env_config_rejects_unknown_key() -> None:
    # TS-01-04: extra="forbid" is preserved after adding `packages`.
    with pytest.raises(ValidationError):
        WorkerEnvConfig.model_validate(
            {
                "envId": "pvginkel-designassistant-a3efb1",
                "cwd": "DesignAssistant",
                "host": "acme-widgets-a3efb1.envs.example.com",
                "dnsName": "acme-widgets-a3efb1.envs.example.com",
                "memoryLimit": "9Gi",
                "github": {"level": "rw"},
                "packagesz": [],
            }
        )


def test_worker_env_config_kubeconfigs_round_trip() -> None:
    # CN-02/CN-03: the projected kubeconfig entries round-trip on the worker-input contract,
    # each carrying the file's name under ~/.kube and the deployment's description of it.
    default_desc = "read-only on both clusters plus read-write in prd's development namespace"
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "kubeconfigs": [
                {
                    "file": "config",
                    "description": default_desc,
                },
                {"file": "config-prd-write", "description": "an elevated prd-write kubeconfig"},
            ],
        }
    )
    assert [entry.file for entry in cfg.kubeconfigs] == ["config", "config-prd-write"]
    assert cfg.kubeconfigs[1].description == "an elevated prd-write kubeconfig"
    wire = cfg.model_dump(by_alias=True)
    assert wire["kubeconfigs"][0] == {
        "file": "config",
        "description": default_desc,
    }


def test_worker_env_config_kubeconfigs_default_empty() -> None:
    # CN-02/CN-03: an absent list decodes to none projected — the shape a deployment that
    # declares no kubeconfig file composes, and the worker renders no kubeconfig section from.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    assert cfg.kubeconfigs == []


def test_worker_env_config_kubeconfig_entry_rejects_unknown_key() -> None:
    # CN-02: strict decoding still rejects an unknown key inside a projected entry.
    with pytest.raises(ValidationError):
        WorkerEnvConfig.model_validate(
            {
                "envId": "pvginkel-designassistant-a3efb1",
                "cwd": "DesignAssistant",
                "host": "acme-widgets-a3efb1.envs.example.com",
                "dnsName": "acme-widgets-a3efb1.envs.example.com",
                "memoryLimit": "9Gi",
                "github": {"level": "rw"},
                "kubeconfigs": [{"file": "config", "description": "x", "catalogKey": "kubeconfig"}],
            }
        )


def test_worker_env_config_image_builder_round_trip() -> None:
    # R4: the builder present-flag round-trips camelCase ↔ snake_case on the worker-input
    # contract, so the worker reads it declaratively rather than statting the socket dir.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "imageBuilder": True,
        }
    )
    assert cfg.image_builder is True
    assert cfg.model_dump(by_alias=True)["imageBuilder"] is True


def test_worker_env_config_image_builder_defaults_false() -> None:
    # R4: an absent flag decodes to False and serializes as a present `imageBuilder` key —
    # an env config authored before the builder existed reads as "no builder".
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    assert cfg.image_builder is False
    assert cfg.model_dump(by_alias=True)["imageBuilder"] is False


# --- worker-input composed facts (slice 218) --------------------------------------------


def test_worker_env_config_requires_the_host_the_name_and_the_memory_limit() -> None:
    # The file that describes a pod says what it is reached at, what it is called and its memory
    # limit: a config without them is rejected rather than decoded into a blank rundown. The first
    # two are null where the env has none, which is an answer and no omission.
    with pytest.raises(ValidationError) as exc:
        WorkerEnvConfig.model_validate(
            {
                "envId": "pvginkel-designassistant-a3efb1",
                "cwd": "DesignAssistant",
                "github": {"level": "rw"},
            }
        )
    assert {err["loc"][0] for err in exc.value.errors()} == {"host", "dnsName", "memoryLimit"}

    unreached = WorkerEnvConfig.model_validate(
        {
            "envId": "acme-widgets-a3efb1",
            "cwd": "Widgets",
            "host": None,
            "dnsName": None,
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    wire = unreached.model_dump(by_alias=True)
    assert wire["host"] is None and wire["dnsName"] is None


def test_worker_env_config_ports_round_trip() -> None:
    # The application ports the POD was composed with, in the same `Port` shape surface ① projects
    # — name, port, type and the URL the type derives (none for a raw L4 port).
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "ports": [
                {
                    "name": "web",
                    "port": 5000,
                    "type": "http",
                    "url": "http://acme-widgets-a3efb1.envs.example.com:5000",
                },
                {"name": "raw", "port": 6000, "type": "tcp"},
            ],
        }
    )
    assert [p.name for p in cfg.ports] == ["web", "raw"]
    assert cfg.ports[0].type is PortType.http
    assert cfg.ports[0].url == "http://acme-widgets-a3efb1.envs.example.com:5000"
    assert cfg.ports[1].url is None
    assert cfg.model_dump(by_alias=True)["ports"][0]["name"] == "web"


def test_worker_env_config_services_round_trip() -> None:
    # A composed service sidecar is its catalog name, the ports it publishes, each in the
    # `ExposedPort` shape, and the memory limit its container was composed with; `exposedPorts`
    # and `memoryLimit` are the camelCase wire keys.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "services": [
                {
                    "name": "minio",
                    "exposedPorts": [
                        {
                            "port": 9000,
                            "type": "http",
                            "url": "http://acme-widgets-a3efb1.envs.example.com:9000",
                        }
                    ],
                    "memoryLimit": "512Mi",
                },
                {"name": "postgres", "memoryLimit": "1Gi"},
            ],
        }
    )
    assert [s.name for s in cfg.services] == ["minio", "postgres"]
    assert cfg.services[0].exposed_ports[0].port == 9000
    assert cfg.services[1].exposed_ports == []
    assert [s.memory_limit for s in cfg.services] == ["512Mi", "1Gi"]
    wire = cfg.model_dump(by_alias=True)
    assert wire["services"][0]["exposedPorts"][0]["type"] == "http"
    assert wire["services"][1]["memoryLimit"] == "1Gi"


def test_worker_service_memory_limit_is_required() -> None:
    # Slice 253 (D170): no default — an env.json service entry without its limit is refused rather
    # than read as a service with none.
    with pytest.raises(ValidationError) as exc:
        WorkerService.model_validate({"name": "postgres", "exposedPorts": []})
    assert [e["loc"] for e in exc.value.errors()] == [("memoryLimit",)]


def test_service_status_last_termination_is_required_and_nullable() -> None:
    # Slice 253 (D170): `lastTermination` has no default — null is a statement the producer makes
    # (the container has not terminated), never what an unfilled construction reads as. The same
    # holds for each of the termination's three fields.
    with pytest.raises(ValidationError) as exc:
        ServiceStatus.model_validate({"name": "postgres", "state": "ready"})
    assert [e["loc"] for e in exc.value.errors()] == [("lastTermination",)]
    with pytest.raises(ValidationError) as exc:
        ServiceTermination.model_validate({})
    assert sorted(e["loc"] for e in exc.value.errors()) == [
        ("exitCode",),
        ("finishedAt",),
        ("reason",),
    ]

    never = ServiceStatus.model_validate(
        {"name": "postgres", "state": "ready", "lastTermination": None}
    )
    assert never.last_termination is None
    assert never.model_dump(by_alias=True, mode="json")["lastTermination"] is None


def test_service_status_last_termination_round_trips_a_full_timestamp() -> None:
    # Slice 253: `finishedAt` is an instant, with its date, time and offset, so a reader can order
    # it against another moment.
    killed = ServiceStatus.model_validate(
        {
            "name": "postgres",
            "state": "ready",
            "lastTermination": {
                "reason": "OOMKilled",
                "exitCode": 137,
                "finishedAt": "2026-11-12T08:15:30Z",
            },
        }
    )
    assert killed.last_termination is not None
    assert killed.last_termination.finished_at == datetime(2026, 11, 12, 8, 15, 30, tzinfo=UTC)
    assert killed.model_dump(by_alias=True, mode="json")["lastTermination"] == {
        "reason": "OOMKilled",
        "exitCode": 137,
        "finishedAt": "2026-11-12T08:15:30Z",
    }


def test_worker_env_config_ports_services_and_samba_default_empty() -> None:
    # A manifest declaring no port and no service, on a deployment composing no Samba sidecar:
    # the three keys are present and empty/false rather than absent.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    assert cfg.ports == []
    assert cfg.services == []
    assert cfg.samba is False
    wire = cfg.model_dump(by_alias=True)
    assert wire["ports"] == [] and wire["services"] == [] and wire["samba"] is False


def test_worker_env_config_samba_round_trip() -> None:
    # The Samba present-flag rides the same present-flag shape as `imageBuilder` / `fleetAdmin`.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "samba": True,
        }
    )
    assert cfg.samba is True
    assert cfg.model_dump(by_alias=True)["samba"] is True


def test_worker_env_config_sandbox_app_armor_profile_defaults_none_and_round_trips() -> None:
    # Slice 249: a file without the key — a pod composed while the deployment key was unset, or by
    # a controller that predates it — reads None, the worker's "no profile on this pod"; set, it
    # carries the profile name verbatim on its camelCase wire key.
    base = {
        "envId": "pvginkel-designassistant-a3efb1",
        "cwd": "DesignAssistant",
        "host": "acme-widgets-a3efb1.envs.example.com",
        "dnsName": "acme-widgets-a3efb1.envs.example.com",
        "memoryLimit": "9Gi",
        "github": {"level": "rw"},
    }
    assert WorkerEnvConfig.model_validate(base).sandbox_app_armor_profile is None
    cfg = WorkerEnvConfig.model_validate({**base, "sandboxAppArmorProfile": "kubecoder-sandbox"})
    assert cfg.sandbox_app_armor_profile == "kubecoder-sandbox"
    assert cfg.model_dump(by_alias=True)["sandboxAppArmorProfile"] == "kubecoder-sandbox"


# --- worker-input `instructions` + instructionSections (slice 077, D147) -----------------


def test_worker_preamble_instructions_round_trips() -> None:
    # SC-06: WorkerPreamble carries a single `instructions` string on the `instructions` wire key;
    # camelCase (single word) round-trips.
    preamble = WorkerPreamble.model_validate({"instructions": "python 3.13 monorepo"})
    assert preamble.instructions == "python 3.13 monorepo"
    assert preamble.model_dump(by_alias=True) == {"instructions": "python 3.13 monorepo"}


def test_worker_preamble_instructions_default_empty_and_omitted_minimal() -> None:
    # SC-06: `instructions` defaults to "" so a bare WorkerPreamble is the empty wire object when
    # dumped with exclude_defaults (the minimal-fixture {} shape the codegen relies on).
    preamble = WorkerPreamble()
    assert preamble.instructions == ""
    assert preamble.model_dump(by_alias=True, exclude_defaults=True) == {}


def test_worker_preamble_rejects_retired_facts_key() -> None:
    # SC-06: the retired `facts` key is rejected under extra="forbid".
    with pytest.raises(ValidationError):
        WorkerPreamble.model_validate({"facts": ["python 3.13"]})


def test_instruction_section_round_trips() -> None:
    # SC-07: the InstructionSection entry carries required `name` + `instructions` on their own
    # wire keys and round-trips camelCase ↔ snake_case.
    section = InstructionSection.model_validate(
        {"name": "postgres", "instructions": "listens on :5432"}
    )
    assert section.name == "postgres"
    assert section.instructions == "listens on :5432"
    assert section.model_dump(by_alias=True) == {
        "name": "postgres",
        "instructions": "listens on :5432",
    }


@pytest.mark.parametrize("missing", [{"name": "postgres"}, {"instructions": "listens on :5432"}])
def test_instruction_section_requires_both_fields(missing: dict[str, str]) -> None:
    # SC-07: both `name` and `instructions` are required — neither has a default.
    with pytest.raises(ValidationError):
        InstructionSection.model_validate(missing)


def test_instruction_section_rejects_unknown_key() -> None:
    # SC-07: extra="forbid" — an unknown key on the entry is rejected.
    with pytest.raises(ValidationError):
        InstructionSection.model_validate({"name": "postgres", "instructions": "x", "nope": 1})


def test_worker_env_config_instruction_sections_round_trip() -> None:
    # SC-08: WorkerEnvConfig carries an ordered `instructionSections` list of entries that
    # round-trips camelCase ↔ snake_case and preserves order.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
            "instructionSections": [
                {"name": "postgres", "instructions": "listens on :5432"},
                {"name": "esp-idf", "instructions": "flash with idf.py flash"},
            ],
        }
    )
    assert [s.name for s in cfg.instruction_sections] == ["postgres", "esp-idf"]
    assert isinstance(cfg.instruction_sections[0], InstructionSection)
    wire = cfg.model_dump(by_alias=True)
    assert wire["instructionSections"] == [
        {"name": "postgres", "instructions": "listens on :5432"},
        {"name": "esp-idf", "instructions": "flash with idf.py flash"},
    ]


def test_worker_env_config_instruction_sections_default_empty_and_omitted() -> None:
    # SC-08: `instructionSections` defaults to an empty list and is omitted on the minimal wire.
    cfg = WorkerEnvConfig.model_validate(
        {
            "envId": "pvginkel-designassistant-a3efb1",
            "cwd": "DesignAssistant",
            "host": "acme-widgets-a3efb1.envs.example.com",
            "dnsName": "acme-widgets-a3efb1.envs.example.com",
            "memoryLimit": "9Gi",
            "github": {"level": "rw"},
        }
    )
    assert cfg.instruction_sections == []
    assert "instructionSections" not in cfg.model_dump(by_alias=True, exclude_defaults=True)


def _sample_setup_status() -> SetupStatus:
    return SetupStatus(
        overall=SetupStepStatus.running,
        steps=[
            SetupStep(
                name="apt-install",
                command="apt-get install -y openjdk-8-jdk",
                status=SetupStepStatus.succeeded,
                output_tail="Setting up openjdk-8-jdk ...",
            ),
            SetupStep(
                name="uv-sync",
                command="uv sync",
                status=SetupStepStatus.running,
                output_tail="Resolved 42 packages",
            ),
            SetupStep(
                name="pnpm-install",
                command="pnpm install",
                status=SetupStepStatus.skipped,
            ),
        ],
    )


def test_setup_status_round_trips_camel_case() -> None:
    # TS-02-01: a mixed succeeded/running/skipped SetupStatus round-trips by alias.
    status = _sample_setup_status()
    wire = status.model_dump(by_alias=True)
    assert wire["overall"] == "running"
    first = wire["steps"][0]
    assert set(first) == {"name", "command", "status", "outputTail"}
    assert first["status"] == "succeeded"
    assert first["outputTail"] == "Setting up openjdk-8-jdk ..."
    assert wire["steps"][1]["status"] == "running"
    assert wire["steps"][2]["status"] == "skipped"
    assert wire["steps"][2]["outputTail"] == ""
    assert SetupStatus.model_validate(wire) == status


def test_setup_step_failed_case_round_trips() -> None:
    # TS-02-02: a failed step is representable as advisory with command + output tail.
    step = SetupStep(
        name="apt-install",
        command="apt-get install -y nonexistent-package",
        status=SetupStepStatus.failed,
        output_tail="E: Unable to locate package nonexistent-package",
    )
    wire = step.model_dump(by_alias=True)
    assert wire["status"] == "failed"
    assert wire["command"] == "apt-get install -y nonexistent-package"
    assert wire["outputTail"] == "E: Unable to locate package nonexistent-package"
    assert SetupStep.model_validate(wire) == step


def test_setup_step_skipped_case_round_trips() -> None:
    # TS-02-03: a skipped step with the default (empty) output tail round-trips.
    step = SetupStep(name="pnpm-install", command="pnpm install", status=SetupStepStatus.skipped)
    wire = step.model_dump(by_alias=True)
    assert wire["status"] == "skipped"
    assert wire["outputTail"] == ""
    assert SetupStep.model_validate(wire) == step


def test_setup_step_rejects_readiness_status_value() -> None:
    # TS-02-04: SetupStepStatus is a closed enum distinct from the readiness StepStatus.
    payload = {
        "name": "uv-sync",
        "command": "uv sync",
        "status": "in-progress",  # a readiness StepStatus value, not a SetupStepStatus member
    }
    with pytest.raises(ValidationError):
        SetupStep.model_validate(payload)


def _sample_worker_status(
    *, setup: SetupStatus | None = None, setup_final: bool = False
) -> WorkerStatus:
    return WorkerStatus(
        env_id="pvginkel-designassistant-a3efb1",
        phase="ready",
        code_tunnel=TunnelStatus(
            state=TunnelState.active,
            url="vscode://vscode-remote/tunnel+kubecoder-a3efb1/work/DesignAssistant/DesignAssistant.code-workspace",
        ),
        sshd=SshdStatus(
            state=SshdState.running,
            opens="/work/DesignAssistant/DesignAssistant.code-workspace",
            certificate_not_after=datetime(2026, 6, 23, 18, 25, 10, tzinfo=UTC),
        ),
        editor=EditorStatus(
            state=EditorState.running,
            opens="/work/DesignAssistant/DesignAssistant.code-workspace",
            port=44558,
        ),
        https=HttpsStatus(
            state=HttpsState.serving,
            certificate=HeldCertificate(
                host="acme-widgets-a3efb1.envs.example.com",
                not_after=datetime(2026, 6, 23, 18, 25, 10, tzinfo=UTC),
                root="3f9a1c2b5d7e9f0a1b2c3d4e5f60718293a4b5c6",
            ),
        ),
        setup=setup,
        setup_final=setup_final,
        activity=EnvActivity(in_use=False),
    )


def test_worker_status_setup_round_trips() -> None:
    # TS-03-01: the live /status surface carries the advisory setup status.
    status = _sample_worker_status(setup=_sample_setup_status())
    wire = status.model_dump(by_alias=True)
    assert wire["setup"]["overall"] == "running"
    assert wire["setup"]["steps"][0]["outputTail"] == "Setting up openjdk-8-jdk ..."
    assert WorkerStatus.model_validate(wire) == status


def test_worker_status_setup_absent_by_default() -> None:
    # TS-03-02: setup defaults absent (| None = None), like the other optional fields.
    status = _sample_worker_status()
    assert status.setup is None
    assert status.model_dump(by_alias=True)["setup"] is None


def test_worker_status_setup_final_rides_the_status_and_is_required() -> None:
    # TS-160-02: the finality claim is a WorkerStatus field of its own (`setupFinal` on the
    # wire), it round-trips, and it is required — a payload omitting it is rejected rather
    # than silently defaulted.
    status = _sample_worker_status(setup=_sample_setup_status(), setup_final=True)
    wire = status.model_dump(by_alias=True)
    assert wire["setupFinal"] is True
    assert WorkerStatus.model_validate(wire) == status
    del wire["setupFinal"]
    with pytest.raises(ValidationError):
        WorkerStatus.model_validate(wire)


def test_worker_status_carries_the_whole_session_set() -> None:
    # `/status` reports every Claude Code session, both kinds.
    session = SessionView(
        name="claude-2",
        title="Investigating the failing round-trip test",
        state=SessionState.running,
        mode=SessionMode.headless,
        cwd="proj",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        working=True,
    )
    status = _sample_worker_status()
    status.sessions = [session]
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["sessions"] == [
        {
            "name": "claude-2",
            "title": "Investigating the failing round-trip test",
            "state": "running",
            "mode": "headless",
            "cwd": "proj",
            "lastActivityAt": "2026-06-19T12:34:56Z",
            "working": True,
            "sessionId": None,
        }
    ]
    assert WorkerStatus.model_validate(wire) == status


def test_worker_status_no_sessions_is_the_empty_list() -> None:
    # The resting value: a worker with no sessions at all reports `[]`, never null, and a payload
    # omitting the key reads the same.
    status = _sample_worker_status()
    assert status.sessions == []
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["sessions"] == []
    del wire["sessions"]
    assert WorkerStatus.model_validate(wire).sessions == []


def test_worker_status_activity_is_required_and_round_trips() -> None:
    # slice 243: `/status` always carries the environment's use — a payload omitting it is
    # rejected rather than read as "not in use" — and both members ride camelCase.
    status = _sample_worker_status()
    status.activity = EnvActivity(
        in_use=True, last_used_at=datetime(2026, 10, 9, 7, 12, 0, tzinfo=UTC)
    )
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["activity"] == {"inUse": True, "lastUsedAt": "2026-10-09T07:12:00Z"}
    assert WorkerStatus.model_validate(wire) == status

    del wire["activity"]
    with pytest.raises(ValidationError):
        WorkerStatus.model_validate(wire)


def test_env_activity_in_use_is_required_and_an_absent_last_use_is_none() -> None:
    # slice 243: `inUse` has no default, so a producer that omits it is a parse error; an absent
    # `lastUsedAt` — what the Go side sends for a worker that has seen no use — reads as none.
    activity = EnvActivity.model_validate({"inUse": False})
    assert activity.in_use is False
    assert activity.last_used_at is None
    with pytest.raises(ValidationError):
        EnvActivity.model_validate({"lastUsedAt": "2026-10-09T07:12:00Z"})


def test_worker_status_sshd_is_required_and_round_trips() -> None:
    # 170 CT-02: `/status` always carries the sshd block — like `codeTunnel`, never absent — and
    # `certificateNotAfter` is the camelCase wire key. It says what a Remote-SSH window opens and
    # builds no link of its own. A payload omitting the block is rejected.
    status = _sample_worker_status()
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["sshd"] == {
        "state": "running",
        "opens": "/work/DesignAssistant/DesignAssistant.code-workspace",
        "certificateNotAfter": "2026-06-23T18:25:10Z",
    }
    assert WorkerStatus.model_validate(wire) == status

    del wire["sshd"]
    with pytest.raises(ValidationError):
        WorkerStatus.model_validate(wire)


def test_editor_state_vocabulary_is_closed() -> None:
    # The editor runs in every environment, so its states have no `disabled`; `failed`
    # alternates with `starting` while the worker restarts it. An unknown slug is rejected.
    assert [m.value for m in EditorState] == ["starting", "running", "failed"]
    with pytest.raises(ValidationError):
        EditorStatus.model_validate({"state": "disabled"})


def test_worker_status_editor_is_required_and_round_trips() -> None:
    # `/status` always carries the editor's entry, and `opens` and the gate's `port` are present
    # nulls while the editor is not running. A payload omitting the entry is rejected.
    status = _sample_worker_status()
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["editor"] == {
        "state": "running",
        "opens": "/work/DesignAssistant/DesignAssistant.code-workspace",
        "port": 44558,
    }
    assert WorkerStatus.model_validate(wire) == status
    assert EditorStatus(state=EditorState.starting).model_dump(by_alias=True) == {
        "state": "starting",
        "opens": None,
        "port": None,
    }

    del wire["editor"]
    with pytest.raises(ValidationError):
        WorkerStatus.model_validate(wire)


def test_editor_token_round_trips_and_is_required() -> None:
    # The token route's body is the token alone; a body without it is rejected.
    token = EditorToken(token="9f2c4e7a1b3d5f60")
    assert token.model_dump(by_alias=True) == {"token": "9f2c4e7a1b3d5f60"}
    assert EditorToken.model_validate({"token": "9f2c4e7a1b3d5f60"}) == token
    with pytest.raises(ValidationError):
        EditorToken.model_validate({})


def test_worker_status_https_is_required_and_round_trips() -> None:
    # `/status` always carries the entry, and says of a certificate the worker holds for what host
    # it is, until when and from which root. Without one the certificate is a present null.
    status = _sample_worker_status()
    wire = status.model_dump(by_alias=True, mode="json")
    assert wire["https"] == {
        "state": "serving",
        "certificate": {
            "host": "acme-widgets-a3efb1.envs.example.com",
            "notAfter": "2026-06-23T18:25:10Z",
            "root": "3f9a1c2b5d7e9f0a1b2c3d4e5f60718293a4b5c6",
        },
    }
    assert WorkerStatus.model_validate(wire) == status
    assert HttpsStatus(state=HttpsState.awaiting_certificate).model_dump(by_alias=True) == {
        "state": "awaiting-certificate",
        "certificate": None,
    }

    del wire["https"]
    with pytest.raises(ValidationError):
        WorkerStatus.model_validate(wire)


def test_https_certificate_is_whole_every_time() -> None:
    # The PUT body: the key and the chain, both required, camelCase on the wire.
    push = HttpsCertificate(private_key="a key\n", certificate_chain="its own\nthe next\n")
    wire = push.model_dump(by_alias=True)
    assert wire == {"privateKey": "a key\n", "certificateChain": "its own\nthe next\n"}
    assert HttpsCertificate.model_validate(wire) == push
    for missing in wire:
        with pytest.raises(ValidationError):
            HttpsCertificate.model_validate({k: v for k, v in wire.items() if k != missing})


def test_worker_env_config_https_ports_are_a_list_of_number_pairs() -> None:
    # Absent reads as none, which is the env file of a deployment with an HTTPS proxy.
    bare = WorkerEnvConfig(
        env_id="acme-widgets-a3efb1",
        cwd="Widgets",
        host="192.0.2.37",
        dns_name=None,
        memory_limit="9Gi",
        github=WorkerGithub(level=GithubLevel.rw),
    )
    assert bare.https_ports == []
    composed = bare.model_copy(update={"https_ports": [WorkerHttpsPort(port=5000, pod_port=44560)]})
    wire = composed.model_dump(by_alias=True)
    assert wire["httpsPorts"] == [{"port": 5000, "podPort": 44560}]
    assert WorkerEnvConfig.model_validate(wire) == composed


def test_sshd_status_certificate_absent_is_a_present_null() -> None:
    # 170 CT-02: a bare host key is a RUNNING sshd, not a failure — the certificate's expiry is
    # simply null, and it serialises as a present null key like every other optional (D083).
    status = SshdStatus(state=SshdState.running)
    assert status.model_dump(by_alias=True, mode="json") == {
        "state": "running",
        "opens": None,
        "certificateNotAfter": None,
    }


def test_sshd_host_identity_round_trips_with_an_optional_certificate() -> None:
    # 170 CT-02: the PUT body is the WHOLE identity every time — a required private key plus the
    # certificate the controller holds, null when it holds none. camelCase on the wire.
    identity = SshdHostIdentity(
        private_key="-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\n",
        certificate="ssh-ed25519-cert-v01@openssh.com AAAA host\n",
    )
    wire = identity.model_dump(by_alias=True)
    assert set(wire) == {"privateKey", "certificate"}
    assert SshdHostIdentity.model_validate(wire) == identity

    bare = SshdHostIdentity(private_key="-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\n")
    assert bare.model_dump(by_alias=True)["certificate"] is None
    with pytest.raises(ValidationError):
        SshdHostIdentity.model_validate({"certificate": None})


def test_worker_env_config_sshd_block_is_optional_and_camel_cased() -> None:
    # 170 CT-03: the ConfigMap's sshd block is absent when the capability is not composed (the
    # worker then answers 409 on both sshd routes), and carries port/authorizedKeys when it is.
    # Every field is required inside the block — the controller composes it whole or not at all.
    bare = WorkerEnvConfig(
        env_id="pvginkel-designassistant-a3efb1",
        cwd="DesignAssistant",
        host="acme-widgets-a3efb1.envs.example.com",
        dns_name="acme-widgets-a3efb1.envs.example.com",
        memory_limit="9Gi",
        github=WorkerGithub(level=GithubLevel.rw),
    )
    assert bare.sshd is None
    assert bare.model_dump(by_alias=True)["sshd"] is None

    composed = WorkerEnvConfig(
        env_id="pvginkel-designassistant-a3efb1",
        cwd="DesignAssistant",
        host="acme-widgets-a3efb1.envs.example.com",
        dns_name="acme-widgets-a3efb1.envs.example.com",
        memory_limit="9Gi",
        github=WorkerGithub(level=GithubLevel.rw),
        sshd=WorkerSshd(
            port=44522,
            authorized_keys=["ssh-ed25519 AAAA pieter@workstation"],
        ),
    )
    wire = composed.model_dump(by_alias=True)
    assert wire["sshd"] == {
        "port": 44522,
        "authorizedKeys": ["ssh-ed25519 AAAA pieter@workstation"],
    }
    assert WorkerEnvConfig.model_validate(wire) == composed
    with pytest.raises(ValidationError):
        WorkerSshd.model_validate({"port": 44522})


def test_setup_final_stays_off_the_multi_surface_setup_status() -> None:
    # TS-160-03: the raw claim is worker->controller only, so it stays off SetupStatus, which
    # Environment.setup carries verbatim onto surfaces (1) and (2), and off Environment under its
    # own name. What surfaces (1)/(2) carry is the controller's derivation of it, `setup_running`
    # (164 P1) — a projected field, not the worker's claim forwarded.
    assert "setup_final" not in SetupStatus.model_fields
    assert "setup_final" not in Environment.model_fields
    assert "setup_running" in Environment.model_fields


def test_environment_setup_running_is_required_and_round_trips() -> None:
    # 164 CT-P1-01: the setup-running flag is a required Environment field — a payload omitting
    # `setupRunning` is rejected rather than silently defaulted to a finished setup — and it rides
    # the wire camelCase on both surfaces (one schema for reads and events).
    env = _sample_environment()
    env.setup_running = True
    wire = env.model_dump(by_alias=True)
    assert wire["setupRunning"] is True
    assert Environment.model_validate(wire) == env
    del wire["setupRunning"]
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_environment_setup_round_trips() -> None:
    # TS-03-03: Environment carries the SAME SetupStatus shape verbatim (D-1).
    env = _sample_environment()
    env.setup = _sample_setup_status()
    wire = env.model_dump(by_alias=True)
    assert wire["setup"]["overall"] == "running"
    assert wire["setup"]["steps"][0]["status"] == "succeeded"
    assert Environment.model_validate(wire) == env


def test_environment_setup_absent_by_default() -> None:
    # TS-03-04: a default Environment remains valid with setup absent.
    env = _sample_environment()
    wire = env.model_dump(by_alias=True)
    assert env.setup is None
    assert wire["setup"] is None
    assert Environment.model_validate(wire) == env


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
                was_working=True,
                title="Investigating the failing round-trip test",
                transcript_mtime=datetime(2026, 6, 19, 12, 39, 58, tzinfo=UTC),
                transcript_size=48123,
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
    # slice 133: the restore-nudge evidence, present-but-null when unset (D083).
    assert "wasWorking" in first
    assert first["wasWorking"] is None
    assert wire["sessions"][1]["wasWorking"] is True
    # slice 217: the display fields serialize on the same D083 terms.
    assert first["title"] is None
    assert wire["sessions"][1]["title"] == "Investigating the failing round-trip test"
    assert wire["sessions"][1]["transcriptSize"] == 48123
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


def _pre_133_registry_row() -> dict[str, str]:
    """A registry row as written before slice 133 — no evidence key at all."""
    return {
        "name": "claude",
        "sessionId": "sess-abc",
        "cwd": "proj",
        "lastActivityAt": "2026-06-19T12:34:56Z",
        "status": "was-running",
    }


def test_session_entry_without_was_working_reads_as_not_working() -> None:
    # TS-01-04 (slice 133): a registry file written before the field parses, and its rows read
    # as no evidence — which is what makes the restore leave them un-nudged.
    state = RuntimeState.model_validate({"sessions": [_pre_133_registry_row()]})
    assert state.sessions[0].was_working is None


@pytest.mark.parametrize("value", [True, False])
def test_session_entry_was_working_round_trips(value: bool) -> None:
    # TS-01-05 (slice 133): both explicit verdicts survive the persist/parse hop. `false` must
    # stay distinguishable from `true` on the wire — the worker rewrites the verdict at every
    # capture point, so a dropped `false` would leave a stale evidence claim standing.
    entry = SessionEntry.model_validate({**_pre_133_registry_row(), "wasWorking": value})
    assert entry.was_working is value
    assert SessionEntry.model_validate(entry.model_dump(by_alias=True, mode="json")) == entry


def test_session_entry_rejects_the_pre_149_evidence_key() -> None:
    # TS-01-06 (slice 149): the evidence field is `wasWorking`, and the name it used to share
    # with the unrelated headless `ResultEvent.interrupted` is gone rather than aliased —
    # `extra="forbid"` is what makes a half-applied rename loud instead of silently ignored.
    with pytest.raises(ValidationError):
        SessionEntry.model_validate({**_pre_133_registry_row(), "interrupted": True})


def test_session_entry_without_nudge_queued_reads_as_no_nudge() -> None:
    # slice 200: a registry row written before the queued-nudge field parses, and reads as no
    # nudge queued — the same harmless miss an absent `wasWorking` degrades to.
    state = RuntimeState.model_validate({"sessions": [_pre_133_registry_row()]})
    assert state.sessions[0].nudge_queued is None


@pytest.mark.parametrize("value", [True, False])
def test_session_entry_nudge_queued_round_trips(value: bool) -> None:
    # slice 200: both explicit values survive the persist/parse hop, so a queued request the
    # restore has not yet consumed reads back exactly as the tool wrote it.
    entry = SessionEntry.model_validate({**_pre_133_registry_row(), "nudgeQueued": value})
    assert entry.nudge_queued is value
    assert SessionEntry.model_validate(entry.model_dump(by_alias=True, mode="json")) == entry


def test_session_entry_without_display_fields_reads_as_untitled() -> None:
    # slice 217: a registry row written before the display fields parses, and reads as no title
    # and no transcript stat — the storage-layout tolerance rule. Such a row shows its session
    # name until the worker rewrites it.
    state = RuntimeState.model_validate({"sessions": [_pre_133_registry_row()]})
    row = state.sessions[0]
    assert row.title is None
    assert row.transcript_mtime is None
    assert row.transcript_size is None


def test_session_entry_display_fields_round_trip() -> None:
    # slice 217: the title and the transcript stat that dates it survive the persist/parse hop
    # together — the stat is what lets a reader tell the stored title stale without re-parsing
    # the transcript, so it must come back exactly as written.
    entry = SessionEntry.model_validate(
        {
            **_pre_133_registry_row(),
            "title": "Investigating the failing round-trip test",
            "transcriptMtime": "2026-06-19T12:34:56Z",
            "transcriptSize": 48123,
        }
    )
    assert entry.title == "Investigating the failing round-trip test"
    assert entry.transcript_mtime == datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC)
    assert entry.transcript_size == 48123
    assert SessionEntry.model_validate(entry.model_dump(by_alias=True, mode="json")) == entry


def test_session_entry_title_survives_without_the_transcript_stat() -> None:
    # slice 217: the three fields are independently optional — a title whose stat is absent
    # parses and stays readable; what it loses is only the ability to be told fresh.
    entry = SessionEntry.model_validate({**_pre_133_registry_row(), "title": "Fixing the drain"})
    assert entry.title == "Fixing the drain"
    assert entry.transcript_mtime is None
    assert entry.transcript_size is None


def test_session_entry_without_the_slice_243_fields_keeps_todays_meaning() -> None:
    # slice 243: a registry row written before the fields parses, its was-working verdict reads as
    # a turn in flight (no shell qualifier), and no nudge exclusion is in effect.
    entry = SessionEntry.model_validate({**_pre_133_registry_row(), "wasWorking": True})
    assert entry.was_working is True
    assert entry.was_working_shell is None
    assert entry.nudge_exclusion is None


@pytest.mark.parametrize("value", [True, False])
def test_session_entry_was_working_shell_round_trips(value: bool) -> None:
    # slice 243: both qualifiers survive the persist/parse hop — `false` (a turn in flight) stays
    # distinguishable from `true` (a background shell after a finished turn).
    entry = SessionEntry.model_validate(
        {**_pre_133_registry_row(), "wasWorking": True, "wasWorkingShell": value}
    )
    assert entry.was_working_shell is value
    assert SessionEntry.model_validate(entry.model_dump(by_alias=True, mode="json")) == entry


def test_session_entry_nudge_exclusion_round_trips_with_and_without_its_prior_use() -> None:
    # slice 243: the prior use an exclusion carries survives the persist/parse hop, and an
    # exclusion whose prior use is unknown (`{}`) is still present — distinct from no exclusion.
    known = SessionEntry.model_validate(
        {**_pre_133_registry_row(), "nudgeExclusion": {"lastUsedAt": "2026-06-19T12:30:00Z"}}
    )
    assert known.nudge_exclusion == NudgeExclusion(
        last_used_at=datetime(2026, 6, 19, 12, 30, 0, tzinfo=UTC)
    )
    unknown = SessionEntry.model_validate({**_pre_133_registry_row(), "nudgeExclusion": {}})
    assert unknown.nudge_exclusion == NudgeExclusion()
    for entry in (known, unknown):
        assert SessionEntry.model_validate(entry.model_dump(by_alias=True, mode="json")) == entry


def test_registry_nudge_facts_stay_off_the_session_view() -> None:
    # slice 243: the two additions are worker-internal, like the evidence fields they sit beside.
    assert "was_working_shell" not in SessionView.model_fields
    assert "nudge_exclusion" not in SessionView.model_fields


def _sample_session_view() -> SessionView:
    return SessionView(
        name="claude",
        title="Investigating the failing round-trip test",
        state=SessionState.running,
        mode=SessionMode.interactive,
        cwd="proj",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        working=True,
    )


def test_session_view_round_trips_camel_case() -> None:
    # TS-02-01
    view = _sample_session_view()
    wire = view.model_dump(by_alias=True)
    assert "lastActivityAt" in wire
    assert wire["state"] == "running"
    assert wire["mode"] == "interactive"  # slice 075: the required kind discriminator
    assert wire["working"] is True
    assert SessionView.model_validate(wire) == view


def test_session_view_working_is_required() -> None:
    # slice 227: `working` is required on both kinds and has no default — a producer that omits it
    # is a parse error, never a silent "not working".
    payload = _sample_session_view().model_dump(by_alias=True)
    del payload["working"]
    with pytest.raises(ValidationError):
        SessionView.model_validate(payload)
    assert SessionView.model_validate({**payload, "working": False}).working is False


def test_session_view_mode_is_required() -> None:
    # TS-02-05 (slice 075): `mode` is required — a payload without it is rejected (this is why
    # the discriminator dodges the CN-05 non-Go-zero-default guard: it has no default at all).
    payload = {
        "name": "claude",
        "title": "Investigating the failing round-trip test",
        "state": "running",
        "cwd": "proj",
        "lastActivityAt": "2026-06-19T12:34:56Z",
        "working": False,
    }
    with pytest.raises(ValidationError):
        SessionView.model_validate(payload)
    assert SessionView.model_validate({**payload, "mode": "headless"}).mode is SessionMode.headless


def test_session_view_state_rejects_was_running() -> None:
    # TS-02-02
    payload = {
        "name": "claude",
        "title": "Investigating the failing round-trip test",
        "state": "was-running",  # registry-only value, never a live state (D2)
        "mode": "interactive",
        "cwd": "proj",
        "lastActivityAt": "2026-06-19T12:34:56Z",
        "working": False,
    }
    with pytest.raises(ValidationError):
        SessionView.model_validate(payload)


def test_session_view_title_round_trips_camel_case() -> None:
    # CT-07 (slice 126): `title` rides the dump under its own single-word alias and survives the
    # parse — the successor to the retired `summary` round-trip.
    view = _sample_session_view()
    wire = view.model_dump(by_alias=True)
    assert wire["title"] == "Investigating the failing round-trip test"
    assert SessionView.model_validate(wire) == view


def test_session_view_title_is_required() -> None:
    # CT-07/CT-17 (slice 126): the retired `summary` was OPTIONAL, so its successor asserts the
    # opposite property — neither a construction nor a wire payload may omit `title`.
    with pytest.raises(ValidationError):
        SessionView(  # type: ignore[call-arg]
            name="claude",
            state=SessionState.running,
            mode=SessionMode.interactive,
            cwd="proj",
            last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
            working=False,
        )
    with pytest.raises(ValidationError):
        SessionView.model_validate(
            {
                "name": "claude",
                "state": "running",
                "mode": "interactive",
                "cwd": "proj",
                "lastActivityAt": "2026-06-19T12:34:56Z",
                "working": False,
            }
        )


def test_session_view_session_id_round_trips_camel_case() -> None:
    # slice 215: the conversation id rides the list path under `sessionId`, beside the `name`
    # handle rather than instead of it, and survives the parse.
    view = _sample_session_view()
    view.session_id = "sess-abc123"
    wire = view.model_dump(by_alias=True)
    assert wire["name"] == "claude"
    assert wire["sessionId"] == "sess-abc123"
    assert SessionView.model_validate(wire) == view


def test_session_view_session_id_is_optional_and_defaults_absent() -> None:
    # slice 215: the field cannot be required — a session with no conversation bound yet (and
    # every interactive one) omits it. A payload without the key parses, and `exclude_none`
    # drops it so the ③ shape is key-absent (D083).
    view = _sample_session_view()
    assert view.session_id is None
    assert view.model_dump(by_alias=True)["sessionId"] is None
    assert "sessionId" not in view.model_dump(by_alias=True, exclude_none=True)
    assert (
        SessionView.model_validate(
            {
                "name": "claude",
                "title": "Investigating the failing round-trip test",
                "state": "running",
                "mode": "interactive",
                "cwd": "proj",
                "lastActivityAt": "2026-06-19T12:34:56Z",
                "working": False,
            }
        ).session_id
        is None
    )


def test_session_view_rejects_the_retired_summary_key() -> None:
    # CT-07 (slice 126): `summary` is DELETED, not renamed — `extra="forbid"` turns a producer
    # that still emits it into a parse error rather than a silently ignored key.
    with pytest.raises(ValidationError):
        SessionView.model_validate(
            {
                "name": "claude",
                "title": "Investigating the failing round-trip test",
                "state": "running",
                "mode": "interactive",
                "cwd": "proj",
                "lastActivityAt": "2026-06-19T12:34:56Z",
                "working": False,
                "summary": "resume hint text",
            }
        )
    assert "summary" not in SessionView.model_fields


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


def test_session_cwds_response_round_trips() -> None:
    # TS-01-01: a non-empty ordered list of /work-relative path strings round-trips; the
    # single-word field's alias equals its name (assert the wire key is `cwds`), and the
    # configured folder rides beside it under its camelCase alias.
    resp = SessionCwdsResponse(
        cwds=["DesignAssistant", "DesignAssistant/docs"],
        configured_cwd="DesignAssistant",
    )
    wire = resp.model_dump(by_alias=True)
    assert wire["cwds"] == ["DesignAssistant", "DesignAssistant/docs"]
    assert wire["configuredCwd"] == "DesignAssistant"
    assert SessionCwdsResponse.model_validate(wire) == resp


def test_session_cwds_response_empty_is_valid() -> None:
    # TS-01-02: an empty candidate list is valid (the empty-set discovery case) — the configured
    # folder still answers, here as the work root itself, which the D087 render leaves absolute.
    resp = SessionCwdsResponse.model_validate({"cwds": [], "configuredCwd": "/work"})
    assert resp.cwds == []
    assert resp.configured_cwd == "/work"


def test_session_cwds_response_requires_configured_cwd() -> None:
    # TS-01-03: `configuredCwd` has no default — a producer that never filled it reds here rather
    # than answering a picker with an empty folder that matches no candidate.
    with pytest.raises(ValidationError):
        SessionCwdsResponse.model_validate({"cwds": ["DesignAssistant"]})


def test_session_start_request_round_trips_with_cwd() -> None:
    # TS-02-01: cwd populated → the wire carries `cwd` and round-trips back equal.
    req = SessionStartRequest(cwd="DesignAssistant/docs")
    wire = req.model_dump(by_alias=True)
    assert wire["cwd"] == "DesignAssistant/docs"
    assert SessionStartRequest.model_validate(wire) == req


def test_session_start_request_cwd_absent_is_none() -> None:
    # TS-02-02: cwd absent ⇒ None (today's cwd-less behaviour).
    req = SessionStartRequest.model_validate({})
    assert req.cwd is None


def test_session_start_request_rejects_suppress_emit() -> None:
    # TS-02-03: extra="forbid" rejects the localhost-local `suppressEmit` key — proving it is
    # NOT on this contract.
    with pytest.raises(ValidationError):
        SessionStartRequest.model_validate({"suppressEmit": True})


def test_session_start_request_initial_prompt_camel_alias_round_trips() -> None:
    # slice 211: the first instruction serializes to the camelCase `initialPrompt` wire name and
    # round-trips back equal, alongside cwd.
    req = SessionStartRequest(cwd="DesignAssistant/docs", initial_prompt="run the test suite")
    wire = req.model_dump(by_alias=True)
    assert wire == {"cwd": "DesignAssistant/docs", "initialPrompt": "run the test suite"}
    assert SessionStartRequest.model_validate(wire) == req


def test_session_start_request_initial_prompt_absent_is_none() -> None:
    # slice 211: absent ⇒ None — a start with no instruction is the pre-slice behaviour, and the
    # two optionals are independent (a cwd-only body still parses).
    assert SessionStartRequest.model_validate({}).initial_prompt is None
    cwd_only = SessionStartRequest.model_validate({"cwd": "DesignAssistant"})
    assert cwd_only.initial_prompt is None and cwd_only.cwd == "DesignAssistant"
    prompt_only = SessionStartRequest.model_validate({"initialPrompt": "run the test suite"})
    assert prompt_only.cwd is None and prompt_only.initial_prompt == "run the test suite"


# --- slice 075: headless session-drive wire shapes ---------------------------------------


def test_session_mode_enum_wire_values() -> None:
    # slice 075: the kind discriminator serializes to its exact two wire slugs.
    assert [m.value for m in SessionMode] == ["interactive", "headless"]


def test_headless_status_enum_wire_values() -> None:
    # slice 075: the queue-less status machine's six slugs, verbatim and in order.
    assert [s.value for s in HeadlessStatus] == [
        "starting",
        "idle",
        "busy",
        "interrupting",
        "ended",
        "error",
    ]


def test_problem_type_session_busy_wire_value() -> None:
    # slice 075: the distinct 409 problem type the worker's send endpoint returns on "busy".
    assert ProblemType.session_busy.value == "session-busy"


def test_status_snapshot_headless_round_trips_camel_case() -> None:
    # slice 075: a fully-populated (headless) snapshot round-trips; the snake_case fields map
    # to their camelCase wire keys (sessionId / lastActivityAt) and the enums to their slugs.
    snap = StatusSnapshot(
        name="claude",
        title="Investigating the failing round-trip test",
        mode=SessionMode.headless,
        cwd="/work/DesignAssistant",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        status=HeadlessStatus.busy,
        turn=3,
        session_id="sess-abc123",
        agent="claude",
        model="sonnet",
    )
    wire = snap.model_dump(by_alias=True)
    assert wire["mode"] == "headless"
    assert wire["status"] == "busy"
    assert wire["turn"] == 3
    assert wire["sessionId"] == "sess-abc123"
    assert "lastActivityAt" in wire  # snake_case last_activity_at → camelCase wire key
    assert StatusSnapshot.model_validate(wire) == snap


def test_status_snapshot_interactive_kind_specific_fields_absent() -> None:
    # slice 075: an interactive snapshot carries `attached` and leaves the headless-only fields
    # (status / turn / sessionId / agent / model) None — the kind-specific optionals default off.
    snap = StatusSnapshot(
        name="claude",
        title="Investigating the failing round-trip test",
        mode=SessionMode.interactive,
        cwd="/work/DesignAssistant",
        last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
        attached=True,
    )
    wire = snap.model_dump(by_alias=True)
    assert wire["attached"] is True
    assert wire["status"] is None
    assert wire["turn"] is None
    assert wire["sessionId"] is None
    assert StatusSnapshot.model_validate(wire) == snap


def test_status_snapshot_requires_shared_fields() -> None:
    # slice 075: name / mode / cwd / lastActivityAt are required on both kinds.
    with pytest.raises(ValidationError):
        StatusSnapshot.model_validate({"name": "claude", "mode": "headless"})


def test_status_snapshot_title_is_required() -> None:
    # CT-08 (slice 126): `title` joins that shared set rather than the kind-specific optionals —
    # a snapshot complete in every other respect is rejected without it.
    payload = {
        "name": "claude",
        "mode": "interactive",
        "cwd": "/work/DesignAssistant",
        "lastActivityAt": "2026-06-19T12:34:56Z",
    }
    with pytest.raises(ValidationError):
        StatusSnapshot.model_validate(payload)
    snap = StatusSnapshot.model_validate({**payload, "title": "Investigating the round-trip test"})
    assert snap.title == "Investigating the round-trip test"
    assert snap.model_dump(by_alias=True)["title"] == "Investigating the round-trip test"


def test_headless_create_request_round_trips_and_renames_reasoning_effort() -> None:
    # slice 075: every optional populated round-trips; `reasoning_effort` aliases to
    # `reasoningEffort` on the wire (the round-1 `effort` → `reasoningEffort` rename).
    req = HeadlessCreateRequest(
        cwd="DesignAssistant/docs",
        resume="sess-prev99",
        agent="claude",
        model="sonnet",
        reasoning_effort="high",
    )
    wire = req.model_dump(by_alias=True)
    assert wire["reasoningEffort"] == "high"
    assert wire["resume"] == "sess-prev99"
    assert HeadlessCreateRequest.model_validate(wire) == req


def test_headless_create_request_all_fields_optional() -> None:
    # slice 075: an empty body is valid (all fields fall back to the env defaults).
    req = HeadlessCreateRequest.model_validate({})
    assert req.cwd is None
    assert req.reasoning_effort is None
    assert req.env == []  # slice 079: absent env ⇒ no pass-through vars
    # slice 179: the flag knobs are False/[]-defaulted, not optional — absent ⇒ flag not passed.
    assert req.disable_slash_commands is False
    assert req.strict_mcp_config is False
    assert req.mcp_config == []
    # slice 194: the inverted knob is False-defaulted the same way — absent ⇒ inbound refused.
    assert req.enable_cross_session_messaging is False
    # slice 249: the sandbox and fleet opt-out knobs are False/[]-defaulted — absent ⇒ unboxed,
    # fleet tools as the environment grants them.
    assert req.sandbox is False
    assert req.sandbox_writable_dirs == []
    assert req.sandbox_read_only_cwd is False
    assert req.disable_fleet_admin is False
    # The fleet tool sends no body for a start equal to the default request, so an empty body must
    # still validate to exactly that.
    assert req == HeadlessCreateRequest()


def test_headless_create_request_rejects_unknown_key() -> None:
    # slice 075: extra="forbid" closes the create body (e.g. the round-1 `effort` key is gone).
    with pytest.raises(ValidationError):
        HeadlessCreateRequest.model_validate({"effort": "high"})


def test_headless_create_request_env_round_trips_ordered() -> None:
    # slice 079: the `env` pass-through list serializes on the `env` wire key (single word, no
    # rename) and round-trips, preserving order and duplicate NAMEs; `,` and `=` are legal inside
    # a value (the CLI validates each NAME=VALUE token before the request, so the contract trusts
    # the shape).
    tokens = ["TZ=UTC", "GREETING=hello,world", "EXPR=a=b", "TZ=Europe/Amsterdam"]
    req = HeadlessCreateRequest(env=tokens)
    wire = req.model_dump(by_alias=True)
    assert wire["env"] == tokens  # order + the duplicate `TZ=` preserved verbatim
    assert HeadlessCreateRequest.model_validate(wire) == req


def test_headless_create_request_env_defaults_empty() -> None:
    # slice 079: an absent `env` defaults to the empty list (no pass-through vars); a present
    # empty list is equivalent to absent.
    assert HeadlessCreateRequest.model_validate({}).env == []
    assert HeadlessCreateRequest.model_validate({"env": []}).env == []


def test_headless_create_request_flag_knobs_round_trip() -> None:
    # slice 179: the two booleans serialize on their camelCase wire keys and round-trip; they are
    # plain bools, so `False` is emitted rather than omitted (the Go projection's `omitempty` is
    # what drops it on the worker side).
    req = HeadlessCreateRequest(disable_slash_commands=True, strict_mcp_config=True)
    wire = req.model_dump(by_alias=True)
    assert wire["disableSlashCommands"] is True
    assert wire["strictMcpConfig"] is True
    assert HeadlessCreateRequest.model_validate(wire) == req
    assert HeadlessCreateRequest().model_dump(by_alias=True)["disableSlashCommands"] is False


def test_headless_create_request_mcp_config_round_trips_ordered() -> None:
    # slice 179: `mcpConfig` is a repeatable pass-through like `env` — never comma-split, order and
    # duplicates preserved. A path and inline JSON are both legal values and neither is validated
    # here; the spawned `claude` rejects a bad one.
    values = [
        ".mcp.json",
        '{"mcpServers":{"probe":{"command":"probe"}}}',
        "a.json,b.json",
        ".mcp.json",
    ]
    req = HeadlessCreateRequest(mcp_config=values)
    wire = req.model_dump(by_alias=True)
    assert wire["mcpConfig"] == values  # order + the duplicate `.mcp.json` preserved verbatim
    assert HeadlessCreateRequest.model_validate(wire) == req


def test_headless_create_request_mcp_config_defaults_empty() -> None:
    # slice 179: an absent `mcpConfig` defaults to the empty list (no `--mcp-config` flags); a
    # present empty list is equivalent to absent.
    assert HeadlessCreateRequest.model_validate({}).mcp_config == []
    assert HeadlessCreateRequest.model_validate({"mcpConfig": []}).mcp_config == []


def test_headless_create_request_cross_session_messaging_knob_round_trips() -> None:
    # slice 194: the opt-in serializes on its camelCase wire key and round-trips. Its polarity is
    # the inverse of the slice-179 knobs: `False` — what an absent field means — is the protection
    # ON (the worker refuses inbound peer turns), and `True` is what suppresses it.
    req = HeadlessCreateRequest(enable_cross_session_messaging=True)
    wire = req.model_dump(by_alias=True)
    assert wire["enableCrossSessionMessaging"] is True
    assert HeadlessCreateRequest.model_validate(wire) == req
    assert HeadlessCreateRequest().model_dump(by_alias=True)["enableCrossSessionMessaging"] is False


def test_headless_create_request_sandbox_knobs_round_trip_on_their_aliases() -> None:
    # slice 249: the three booleans serialize on their camelCase wire keys and round-trip; plain
    # bools, so `False` is emitted rather than omitted, like the slice-179 knobs.
    req = HeadlessCreateRequest(sandbox=True, sandbox_read_only_cwd=True, disable_fleet_admin=True)
    wire = req.model_dump(by_alias=True)
    assert wire["sandbox"] is True
    assert wire["sandboxReadOnlyCwd"] is True
    assert wire["disableFleetAdmin"] is True
    assert HeadlessCreateRequest.model_validate(wire) == req
    default = HeadlessCreateRequest().model_dump(by_alias=True)
    assert default["sandbox"] is False
    assert default["sandboxReadOnlyCwd"] is False
    assert default["disableFleetAdmin"] is False
    assert default["sandboxWritableDirs"] == []


def test_headless_create_request_sandbox_writable_dirs_round_trips_ordered() -> None:
    # slice 249: `sandboxWritableDirs` keeps order and duplicates verbatim; the contract does not
    # validate entries — the worker refuses a relative or missing directory at create.
    dirs = ["/work/scratch", "/work/DesignAssistant/out", "relative/dir", "/work/scratch"]
    req = HeadlessCreateRequest(sandbox_writable_dirs=dirs)
    wire = req.model_dump(by_alias=True)
    assert wire["sandboxWritableDirs"] == dirs  # order + the duplicate `/work/scratch` preserved
    assert HeadlessCreateRequest.model_validate(wire) == req
    empty = HeadlessCreateRequest.model_validate({"sandboxWritableDirs": []})
    assert empty.sandbox_writable_dirs == []


def test_headless_send_request_round_trips() -> None:
    # slice 075: the send body carries the required prompt text.
    req = HeadlessSendRequest(message="run the test suite")
    wire = req.model_dump(by_alias=True)
    assert wire["message"] == "run the test suite"
    assert HeadlessSendRequest.model_validate(wire) == req


def test_headless_send_request_message_is_required() -> None:
    # slice 075: `message` is required — an empty body is rejected.
    with pytest.raises(ValidationError):
        HeadlessSendRequest.model_validate({})


def test_headless_send_request_mid_turn_defaults_off_and_rides_as_mid_turn() -> None:
    # The opt-in rides as camelCase `midTurn`; absent, it is the plain send.
    assert HeadlessSendRequest.model_validate({"message": "hi"}).mid_turn is False
    assert HeadlessSendRequest(message="hi").model_dump(by_alias=True) == {
        "message": "hi",
        "midTurn": False,
    }
    req = HeadlessSendRequest.model_validate({"message": "hi", "midTurn": True})
    assert req.mid_turn is True
    assert HeadlessSendRequest.model_validate(req.model_dump(by_alias=True)) == req


def test_log_event_round_trips() -> None:
    # slice 075: the condensed line + its on-disk byte offset (the reconnect cursor) round-trip.
    event = LogEvent(line="assistant produced output", offset=1024)
    wire = event.model_dump(by_alias=True)
    assert wire == {"line": "assistant produced output", "offset": 1024}
    assert LogEvent.model_validate(wire) == event


def test_message_event_round_trips() -> None:
    # slice 245: one assistant message's whole text, its final flag, its turn and the post-line
    # offset (the reconnect cursor) round-trip under their own wire names.
    text = "First line.\n\nSecond block."
    event = MessageEvent(text=text, final=True, turn=4, offset=2048)
    wire = event.model_dump(by_alias=True)
    assert wire == {"text": text, "final": True, "turn": 4, "offset": 2048}
    assert MessageEvent.model_validate(wire) == event


def test_message_event_final_false_stays_on_the_wire() -> None:
    # slice 245: `final` false is a value, not an absence — it is serialized.
    wire = MessageEvent(text="Running the suite.", final=False, turn=1, offset=10).model_dump(
        by_alias=True, exclude_defaults=True
    )
    assert wire["final"] is False


@pytest.mark.parametrize("missing", ["text", "final", "turn", "offset"])
def test_message_event_every_field_is_required(missing: str) -> None:
    # slice 245: a frame without any one of its four fields is rejected.
    wire = {"text": "Done.", "final": True, "turn": 2, "offset": 99}
    del wire[missing]
    with pytest.raises(ValidationError):
        MessageEvent.model_validate(wire)


def test_result_event_round_trips_camel_case() -> None:
    # slice 075: the terminal event's monotonic turn + optional flags; `is_error` aliases to
    # `isError` on the wire.
    event = ResultEvent(turn=3, result="all tests passed", is_error=True, interrupted=False)
    wire = event.model_dump(by_alias=True)
    assert wire["turn"] == 3
    assert wire["isError"] is True
    assert wire["interrupted"] is False
    assert ResultEvent.model_validate(wire) == event


def test_result_event_minimal_is_turn_only() -> None:
    # slice 075: only `turn` is required; the optional result/flags default to None.
    event = ResultEvent(turn=7)
    assert event.result is None
    assert event.is_error is None
    assert event.interrupted is None
    assert ResultEvent.model_validate({"turn": 7}) == event


def test_session_log_response_round_trips_and_empty_is_valid() -> None:
    # slice 075: condensed lines only (no raw-JSON field); an empty read is valid.
    resp = SessionLogResponse(lines=["assistant produced output", "tool bash exited zero"])
    wire = resp.model_dump(by_alias=True)
    assert wire == {"lines": ["assistant produced output", "tool bash exited zero"]}
    assert SessionLogResponse.model_validate(wire) == resp
    assert SessionLogResponse.model_validate({"lines": []}).lines == []


# --- the fleet stream's non-Environment frame payloads (slices 182, 187) -----------------


def test_agent_notification_round_trips_camel_case() -> None:
    note = AgentNotification(env_id="env-1", message="hello")
    wire = note.model_dump(by_alias=True)
    assert wire == {"envId": "env-1", "message": "hello"}
    assert AgentNotification.model_validate(wire) == note


def test_agent_notification_carries_the_message_and_nothing_else() -> None:
    # The notification frame is the one fact no fetch recovers, and only that: a client of the
    # stream holds the env, so its display name is one it already has.
    assert set(AgentNotification.model_fields) == {"env_id", "message"}


def test_agent_notification_rejects_extra_key() -> None:
    payload = {"envId": "env-1", "message": "hello", "repo": "pvginkel/x"}
    with pytest.raises(ValidationError):
        AgentNotification.model_validate(payload)


def test_environment_list_response_names_what_it_could_not_project() -> None:
    # The fleet envelope carries a second class beside `items`: env-ids whose record is still on
    # the share but whose projection faulted. A client diffing what it holds against `items` alone
    # would read a one-shot read fault as a departure, so the class has to be on the wire.
    listing = EnvironmentListResponse(
        items=[_sample_environment()], unprojectable=["pvginkel-other-b41c07"]
    )
    wire = listing.model_dump(by_alias=True)
    assert wire["unprojectable"] == ["pvginkel-other-b41c07"]
    assert [item["envId"] for item in wire["items"]] == ["pvginkel-designassistant-a3efb1"]
    assert EnvironmentListResponse.model_validate(wire) == listing


def test_environment_list_response_defaults_both_lists_empty() -> None:
    # A fleet with nothing in it and a fleet the controller projected whole both read as `[]`,
    # never as an absent key: the second class is a list a client subtracts, not a flag.
    empty = EnvironmentListResponse()
    assert empty.model_dump(by_alias=True) == {"items": [], "unprojectable": []}
    assert EnvironmentListResponse.model_validate({"items": []}).unprojectable == []


def test_environment_list_response_is_not_the_shared_generic_envelope() -> None:
    # `/repos`, `/repos/recent`, `/profiles` and `/clients` answer `ListResponse[T]`, which must
    # not grow an environments-only class; the fleet is the one list with an envelope of its own.
    assert set(EnvironmentListResponse.model_fields) == {"items", "unprojectable"}
    assert set(ListResponse[RepoItem].model_fields) == {"items"}


def test_environment_gone_round_trips_and_is_the_whole_payload() -> None:
    # The departure frame carries the env-id alone. A client holding last-known state already knows
    # the name and repo of the env that just vanished, so restating them would be a second source.
    gone = EnvironmentGone(env_id="env-1")
    assert gone.model_dump(by_alias=True) == {"envId": "env-1"}
    assert EnvironmentGone.model_validate({"envId": "env-1"}) == gone
    assert set(EnvironmentGone.model_fields) == {"env_id"}


def test_environment_gone_rejects_extra_key() -> None:
    with pytest.raises(ValidationError):
        EnvironmentGone.model_validate({"envId": "env-1", "repo": "pvginkel/x"})


def test_environment_sessions_round_trips_camel_case() -> None:
    frame = EnvironmentSessions(
        env_id="env-1",
        sessions=[
            SessionView(
                name="claude",
                title="Investigating the failing round-trip test",
                state=SessionState.running,
                mode=SessionMode.interactive,
                cwd="proj",
                last_activity_at=datetime(2026, 6, 19, 12, 34, 56, tzinfo=UTC),
                working=True,
            ),
        ],
    )
    wire = frame.model_dump(by_alias=True, mode="json")
    assert wire == {
        "envId": "env-1",
        "sessions": [
            {
                "name": "claude",
                "title": "Investigating the failing round-trip test",
                "state": "running",
                "mode": "interactive",
                "cwd": "proj",
                "lastActivityAt": "2026-06-19T12:34:56Z",
                "working": True,
                "sessionId": None,
            }
        ],
    }
    assert EnvironmentSessions.model_validate(wire) == frame


def test_environment_sessions_names_its_environment_and_carries_the_whole_set() -> None:
    # The frame names the env it is about — which is why `SessionListResponse`, carrying no env
    # id, cannot be the payload — and the set is the whole list, not a delta.
    assert set(EnvironmentSessions.model_fields) == {"env_id", "sessions"}


def test_environment_sessions_empty_set_is_the_empty_list() -> None:
    # The resting value, the `services` / `issues` pattern: an env with no sessions and an env
    # nothing is known about both read as `[]`, never null.
    assert EnvironmentSessions(env_id="env-1").sessions == []
    assert EnvironmentSessions.model_validate({"envId": "env-1"}).sessions == []


def test_environment_sessions_rejects_extra_key() -> None:
    with pytest.raises(ValidationError):
        EnvironmentSessions.model_validate({"envId": "env-1", "sessions": [], "repo": "pvginkel/x"})


def test_pending_client_enrollment_round_trips_camel_case() -> None:
    parked = PendingClientEnrollment(
        request_id="MjE4NmY", name="laptop", verification_code="401337", replaces_existing=True
    )
    wire = parked.model_dump(by_alias=True)
    assert wire == {
        "requestId": "MjE4NmY",
        "name": "laptop",
        "verificationCode": "401337",
        "replacesExisting": True,
    }
    assert PendingClientEnrollment.model_validate(wire) == parked


def test_pending_client_enrollment_carries_the_whole_prompt_and_no_credential() -> None:
    # The frame renders the approve/deny prompt with no follow-up fetch, so every field the prompt
    # shows is here — and the credential is not: it is minted on approval and reaches the asking
    # machine's own poll, once.
    assert set(PendingClientEnrollment.model_fields) == {
        "request_id",
        "name",
        "verification_code",
        "replaces_existing",
    }


def test_pending_client_enrollment_rejects_extra_key() -> None:
    with pytest.raises(ValidationError):
        PendingClientEnrollment.model_validate(
            {
                "requestId": "MjE4NmY",
                "name": "laptop",
                "verificationCode": "401337",
                "replacesExisting": False,
                "credential": "leaked",
            }
        )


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
    }
    assert AgentNotificationForward.model_validate(wire) == fwd


def test_agent_notification_forward_rejects_unknown_kind() -> None:
    # TS-02-03
    payload = {"envId": "env-1", "kind": "reset"}
    with pytest.raises(ValidationError):
        AgentNotificationForward.model_validate(payload)


def test_agent_notification_forward_status_changed_kind_round_trips() -> None:
    # TS-02-04
    fwd = AgentNotificationForward(
        env_id="env-1",
        kind=NotificationKind.status_changed,
    )
    wire = fwd.model_dump(by_alias=True)
    assert wire == {
        "envId": "env-1",
        "kind": "status-changed",
        "message": None,
    }
    assert AgentNotificationForward.model_validate(wire) == fwd


def test_notification_kind_exposes_status_changed_value() -> None:
    # TS-02-05
    assert NotificationKind.status_changed.value == "status-changed"


def test_agent_notification_forward_rejects_env_changed_kind() -> None:
    # TS-02-06: the old kind is a clean break — the renamed value no longer round-trips.
    payload = {"envId": "env-1", "kind": "env-changed"}
    with pytest.raises(ValidationError):
        AgentNotificationForward.model_validate(payload)


# --- TS-03: MCP tool definitions ---------------------------------------------------------


def test_tool_definitions_list_the_two_worker_tools() -> None:
    # TS-03-01
    defs = tool_definitions()
    assert len(defs) == 2
    assert all(isinstance(d, McpToolDefinition) for d in defs)
    by_name = {d.name: d for d in defs}
    assert set(by_name) == {"notification", "queue_resume_nudge"}
    assert all(d.description for d in defs)


def test_queue_resume_nudge_tool_takes_no_argument() -> None:
    # V14: the tool queues a nudge for its CALLER and for nobody else, which starts here — it
    # advertises no argument at all, so no call can name a session.
    schema = {d.name: d for d in tool_definitions()}["queue_resume_nudge"].argument_schema
    assert schema["type"] == "object"
    assert schema["properties"] == {}
    assert "required" not in schema
    assert schema["additionalProperties"] is False
    assert "title" not in schema
    assert "description" not in schema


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


# --- the secret catalog problem type (slice 099) ---------------------------------------


def test_problem_type_secret_catalog_unavailable_wire_value() -> None:
    # CT-32/CT-33: the distinct type for a secret catalog the controller cannot read, or that
    # is missing a key the deployment declares for itself. The slug names the CATALOG, never
    # `.kubecoder/config.yaml` — in both conditions the operator's manifest is fine, so
    # `validation-error` would send them to fix a correct file (slice 099 qa_log Q10).
    assert ProblemType.secret_catalog_unavailable == "secret-catalog-unavailable"
    assert ProblemType("secret-catalog-unavailable") is ProblemType.secret_catalog_unavailable


def test_problem_secret_catalog_unavailable_round_trips_as_problem_body() -> None:
    # The type reaches the wire through a plain RFC 9457 body; `Problem.type` is `str`, so the
    # enum serializes to its slug and parses back unchanged. One type serves both the create
    # path's recorded error and the restart path's 503 (Q10 consequence 4).
    problem = Problem(
        type=ProblemType.secret_catalog_unavailable,
        title="placeholder — the operator-facing wording is the controller's",
        status=503,
    )
    wire = problem.model_dump(by_alias=True)
    assert wire["type"] == "secret-catalog-unavailable"
    assert Problem.model_validate(wire) == problem


def test_problem_type_closure_is_additive() -> None:
    # Slice 099 ADDS one member and changes no existing slug: a renamed or reordered wire value
    # would break every surface that already emits it. Pinning the full closed set is what makes
    # an accidental edit to a neighbouring slug fail here rather than in production.
    assert [t.value for t in ProblemType] == [
        "unauthenticated",
        "forbidden",
        "not-found",
        "environment-unreadable",
        "validation-error",
        "namespace-not-whitelisted",
        "admission-blocked",
        "conflict",
        "name-conflict",
        "worker-unreachable",
        "github-unreachable",
        "secret-catalog-unavailable",
        "capability-unavailable",
        "session-busy",
        "file-too-large",
        "path-outside-work",
        "not-a-file",
        "not-a-directory",
        "editor-token-refused",
        "editor-unreachable",
        "certificate-missing",
        "program-unreachable",
        "internal",
    ]


def test_go_projection_carries_the_environment_unreadable_problem_type() -> None:
    # Same drift-gate argument as the secret-catalog member below: a slug added to `ProblemType`
    # changes the generated Go, and this assertion is what fails inside
    # `pytest packages/kubecoder-contracts` when the regen is skipped.
    repo_root = Path(__file__).resolve().parents[3]
    generated = (repo_root / "worker/internal/contracts/contracts_gen.go").read_text()
    assert (
        'const ProblemTypeEnvironmentUnreadable ProblemType = "environment-unreadable"' in generated
    )


def test_go_projection_carries_the_secret_catalog_problem_type() -> None:
    # `ProblemType` is in the Go closure by an unusual route: no root model references it
    # (`Problem.type` is typed `str`), so the emitter merges it in by hand — see
    # docs/go-codegen.md. Adding a member therefore CHANGES THE GENERATED OUTPUT and engages
    # the drift gate.
    #
    # This assertion reads the committed projection as text so that skipping the regen fails
    # HERE, inside `pytest packages/kubecoder-contracts` — the only suite this package's own
    # `tools/run_tests.py` runs. The codegen guards and the Go round-trip that would otherwise
    # catch it live outside that gate, so without this test a missing regen reaches CI.
    repo_root = Path(__file__).resolve().parents[3]
    generated = (repo_root / "worker/internal/contracts/contracts_gen.go").read_text()
    assert (
        'const ProblemTypeSecretCatalogUnavailable ProblemType = "secret-catalog-unavailable"'
        in generated
    )


def test_go_projection_carries_the_session_title_on_both_models() -> None:
    # CT-07/CT-08 (slice 126): `title` projects as a required (non-pointer, no-omitempty) Go field
    # on BOTH session-carrying models and the retired `summary` is gone. Same placement argument as
    # the assertion above: the codegen guards drive in-memory builders and the drift gate is
    # CI-only, so nothing but a text read of the COMMITTED projection reds on a skipped regen here.
    repo_root = Path(__file__).resolve().parents[3]
    generated = (repo_root / "worker/internal/contracts/contracts_gen.go").read_text()
    for model in ("SessionView", "StatusSnapshot"):
        start = generated.index(f"type {model} struct {{")
        body = generated[start : generated.index("\n}\n", start)]
        assert 'Title string `json:"title"`' in body
        assert "Summary" not in body


def test_go_projection_carries_the_conversation_id_on_both_session_models() -> None:
    # slice 215: `sessionId` projects as an optional (pointer + omitempty) Go field on BOTH
    # session-carrying models, which is what makes an unset id key-absent on surface ③ rather
    # than a present-null. Same placement argument as the assertion above: only a text read of
    # the COMMITTED projection reds on a skipped regen.
    repo_root = Path(__file__).resolve().parents[3]
    generated = (repo_root / "worker/internal/contracts/contracts_gen.go").read_text()
    for model in ("SessionView", "StatusSnapshot"):
        start = generated.index(f"type {model} struct {{")
        body = generated[start : generated.index("\n}\n", start)]
        assert 'SessionId *string `json:"sessionId,omitempty"`' in body


# --- rename request (slice 052) --------------------------------------------------------


def test_rename_environment_request_parses_name() -> None:
    # SC-02: the rename request body carries the new name (wire key `name`).
    req = RenameEnvironmentRequest.model_validate({"name": "My Env"})
    assert req.name == "My Env"
    assert req.model_dump(by_alias=True)["name"] == "My Env"


def test_rename_environment_request_accepts_empty_string() -> None:
    # SC-02: an empty string is a valid clear — the contract is validator-free, the
    # trim/blank-clear semantics are the controller's job.
    req = RenameEnvironmentRequest.model_validate({"name": ""})
    assert req.name == ""


def test_check_manifest_request_carries_the_repo_and_the_manifest_text() -> None:
    req = CheckManifestRequest.model_validate(
        {"repo": "KubeCoderApp/KubeCoder", "manifest": "cwd: KubeCoder\n"}
    )
    assert req.repo == "KubeCoderApp/KubeCoder"
    assert req.manifest == "cwd: KubeCoder\n"
    assert req.model_dump(by_alias=True) == {
        "repo": "KubeCoderApp/KubeCoder",
        "manifest": "cwd: KubeCoder\n",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"repo": "KubeCoderApp/KubeCoder"},
        {"manifest": "cwd: KubeCoder\n"},
        {"repo": "KubeCoderApp/KubeCoder", "manifest": {"cwd": "KubeCoder"}},
        {"repo": "KubeCoderApp/KubeCoder", "manifest": "cwd: KubeCoder\n", "envId": "x"},
    ],
)
def test_check_manifest_request_requires_both_fields_and_takes_no_other(
    body: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        CheckManifestRequest.model_validate(body)


# --- PortType L4 rework (#49) ----------------------------------------------------------


def test_port_type_tcp_udp_member_identifier() -> None:
    # CN-04: the slashed wire value lives behind an identifier-clean member name.
    assert PortType.tcp_udp.value == "tcp/udp"


@pytest.mark.parametrize("value", ["http", "https", "tcp", "udp", "tcp/udp"])
def test_port_type_values_round_trip_on_carrying_models(value: str) -> None:
    # CN-04: each of the five port-type values parses / round-trips on the models that
    # carry the type (ManifestPort, Port, ExposedPort).
    manifest_port = ManifestPort.model_validate({"name": "web", "port": 5000, "type": value})
    assert manifest_port.type == PortType(value)
    assert manifest_port.model_dump(by_alias=True)["type"] == value

    port = Port.model_validate({"name": "web", "port": 5000, "type": value})
    assert port.type == PortType(value)
    assert Port.model_validate(port.model_dump(by_alias=True)) == port

    exposed = ExposedPort.model_validate({"port": 5000, "type": value})
    assert exposed.type == PortType(value)
    assert ExposedPort.model_validate(exposed.model_dump(by_alias=True)) == exposed


def test_port_type_rejects_removed_other_value() -> None:
    # CN-04: the dropped `other` value is now rejected on every carrying model.
    with pytest.raises(ValidationError):
        ManifestPort.model_validate({"name": "web", "port": 5000, "type": "other"})
    with pytest.raises(ValidationError):
        Port.model_validate({"name": "web", "port": 5000, "type": "other"})
    with pytest.raises(ValidationError):
        ExposedPort.model_validate({"port": 5000, "type": "other"})


# --- CN-02: capability-state fields typed with their enums (slice 061) ------------------


def test_code_tunnel_capability_state_rejects_out_of_set_value() -> None:
    # TS-04-01: CodeTunnelCapability.state is now typed TunnelState — an out-of-set string
    # is a loud ValidationError, while a valid slug (and the enum member) still coerces and
    # the default is TunnelState.inactive. The errors list is asserted whole so a second
    # complaint (a missing required field, an extra one) can never let this guard pass vacantly.
    with pytest.raises(ValidationError) as exc:
        CodeTunnelCapability(enabled=True, state="bogus")
    assert [(e["type"], e["loc"]) for e in exc.value.errors()] == [("enum", ("state",))]
    assert CodeTunnelCapability(enabled=True).state is TunnelState.inactive
    assert CodeTunnelCapability(enabled=True, state="inactive").state is TunnelState.inactive
    assert CodeTunnelCapability(enabled=True, state=TunnelState.active).state is TunnelState.active


def test_session_view_state_rejects_out_of_set_value() -> None:
    # TS-04-03: `state` is typed SessionState — an out-of-set string raises; `running` coerces
    # and still dumps to the wire slug `running` (StrEnum equality keeps the byte-identical
    # projection).
    fields = {
        "name": "claude",
        "title": "Investigating the failing round-trip test",
        "mode": SessionMode.interactive,
        "cwd": "/work/DesignAssistant",
        "last_activity_at": datetime(2026, 6, 16, 18, 40, 11, tzinfo=UTC),
        "working": False,
    }
    with pytest.raises(ValidationError):
        SessionView(state="bogus", **fields)
    view = SessionView(state="running", **fields)
    assert view.state is SessionState.running
    assert view.model_dump(by_alias=True)["state"] == "running"


def test_capability_state_sample_helpers_still_construct_with_raw_slugs() -> None:
    # TS-04-04: the existing _sample_* builders pass raw slugs ("inactive") and must keep
    # constructing after the retype — StrEnum coercion holds.
    env = _sample_environment()
    assert env.capabilities.code_tunnel.state is TunnelState.inactive


# --- shared project repos: shared flag + dead-weight report + cleanup (slice 058) --------


def test_extra_repo_shared_absent_defaults_false() -> None:
    # SC-01: an extra repo without the `shared` key defaults to not-shared (single-word plain
    # key, no camelCase alias — cf. `tools`/`tty`).
    repo = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": "Lib"})
    assert repo.shared is False
    assert repo.model_dump(by_alias=True)["shared"] is False


@pytest.mark.parametrize(("value", "expected"), [(True, True), (False, False)])
def test_extra_repo_shared_explicit_value(value: bool, expected: bool) -> None:
    # SC-01: an explicit `shared: true` / `shared: false` parses to the given bool.
    repo = ExtraRepo.model_validate(
        {"url": "https://github.com/pvginkel/Lib", "path": "Lib", "shared": value}
    )
    assert repo.shared is expected
    wire = repo.model_dump(by_alias=True)
    assert wire["shared"] is expected
    # plain single-word key, no alias — proven directly (ManifestBase has no alias_generator),
    # not via the wire key (to_camel("shared") == "shared" would hide an alias if one existed)
    assert ExtraRepo.model_fields["shared"].alias is None
    assert ExtraRepo.model_validate(wire) == repo


def test_manifest_repos_parse_identically_regardless_of_shared() -> None:
    # SC-01: a manifest parses identically whether `shared` is absent, true, or false — absent
    # and false both yield shared == False; true yields True. All three parse successfully.
    absent = Manifest.model_validate({"repos": [{"url": "u", "path": "Lib"}]})
    false = Manifest.model_validate({"repos": [{"url": "u", "path": "Lib", "shared": False}]})
    true = Manifest.model_validate({"repos": [{"url": "u", "path": "Lib", "shared": True}]})
    assert absent.repos[0].shared is False
    assert false.repos[0].shared is False
    assert true.repos[0].shared is True


# --- optional repos[].path, defaulted by git-clone convention (slice 090) ----------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # case is PRESERVED exactly as `git clone` preserves it — `Lib`, never `lib`
        ("https://github.com/pvginkel/Lib", "Lib"),
        ("https://github.com/pvginkel/Lib.git", "Lib"),
        ("https://github.com/pvginkel/Lib/", "Lib"),
        # an ordinary repo's url is NOT GitHub-HTTPS-constrained: the derivation is a general
        # git-clone naming rule, not the controller's GitHub parser
        ("git@github.com:pvginkel/Lib.git", "Lib"),
    ],
)
def test_extra_repo_path_derived_from_url_by_git_clone_convention(url: str, expected: str) -> None:
    # CT-01/CT-06: an omitted `path` derives the folder `git clone <url>` would create — the
    # url's last path segment, trailing '/' ignored, '.git' stripped, case preserved.
    repo = ExtraRepo.model_validate({"url": url})
    assert repo.path == expected


def test_extra_repo_explicit_path_is_never_overridden() -> None:
    # CT-04: the derivation only FILLS an omitted path; it never overrides, rewrites or
    # normalizes an authored one — including one that differs from what the url would derive.
    repo = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": "vendor/x"})
    assert repo.path == "vendor/x"


def test_extra_repo_yaml_empty_path_derives_like_an_omitted_one() -> None:
    # CT-01: `path:` with no value parses to None from YAML, which is an omission in every
    # sense that matters to the author — it derives rather than failing as a type error.
    repo = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": None})
    assert repo.path == "Lib"


def test_extra_repo_authored_traversal_path_is_rejected() -> None:
    # R1 (slice 065, D134): an AUTHORED path's shape is slice 065's to validate — the traversal
    # `..` that 090 deliberately left for this slice is now a parse-time error. 090 still polices
    # only what its own derivation EMITS (the underivable-url tests below), not the authored value.
    with pytest.raises(ValidationError) as exc:
        ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": ".."})
    assert repr("..") in str(exc.value)


@pytest.mark.parametrize("shared", [True, False])
def test_extra_repo_path_derives_for_shared_and_ordinary_alike(shared: bool) -> None:
    # CT-03: a `shared: true` entry also carries a `path` (its pod mount point) and derives it
    # on exactly the same terms — no special case.
    repo = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "shared": shared})
    assert repo.path == "Lib"
    assert repo.shared is shared


def test_manifest_repos_resolve_independently_and_keep_order() -> None:
    # CT-01/CT-02: a mixed list — some entries authored, some derived — resolves each entry
    # independently, in order, and every parsed `path` is a plain str (never None), which is
    # what leaves every consumer untouched.
    manifest = Manifest.model_validate(
        {
            "repos": [
                {"url": "https://github.com/pvginkel/Lib"},
                {"url": "https://github.com/pvginkel/Other.git", "path": "vendor/other"},
                {"url": "git@github.com:pvginkel/Third.git"},
            ]
        }
    )
    assert [repo.path for repo in manifest.repos] == ["Lib", "vendor/other", "Third"]
    assert all(isinstance(repo.path, str) for repo in manifest.repos)


def test_extra_repo_omitted_and_explicit_path_parse_equal() -> None:
    # CT-02: an omitted `path` and an explicit one with the same effective value parse to EQUAL
    # models, so a redundant `path` can be dropped from a manifest without changing what it means.
    derived = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib.git"})
    authored = ExtraRepo.model_validate(
        {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib"}
    )
    assert derived == authored
    assert derived.model_dump() == authored.model_dump()


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com",  # only a host — no path to derive from
        "https://github.com/pvginkel/.git",  # nothing left once '.git' is stripped
        "https://github.com/pvginkel/.",  # '.' is not a usable folder name
        "https://github.com/pvginkel/..",  # '..' — traversal out of the env work root
    ],
)
def test_extra_repo_underivable_url_without_path_is_a_validation_error(url: str) -> None:
    # CT-05: with `path` omitted, a url whose derived segment is empty / '.' / '..' is a
    # PARSE-TIME validation error naming the offending url (the message must be actionable —
    # the operator has to be able to tell which entry is wrong). A derivation that emitted '..'
    # would reach the env work root unchecked.
    with pytest.raises(ValidationError) as exc:
        ExtraRepo.model_validate({"url": url})
    assert url in str(exc.value)


def test_manifest_underivable_url_error_carries_the_entry_index() -> None:
    # CT-05: raising inside ExtraRepo lands on the existing read_manifest -> ManifestInvalid
    # plumbing (422 on restart, default-manifest degrade on create) with the offending entry's
    # index in `loc` for free.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {"repos": [{"url": "https://github.com/pvginkel/Lib"}, {"url": "https://github.com"}]}
        )
    assert exc.value.errors()[0]["loc"][:2] == ("repos", 1)


def test_extra_repo_underivable_url_with_explicit_path_parses() -> None:
    # CT-04/CT-05: the underivable check constrains the DERIVATION's output only. A url the
    # derivation could not use is irrelevant when the operator supplied the path themselves.
    repo = ExtraRepo.model_validate({"url": "https://github.com", "path": "Lib"})
    assert repo.path == "Lib"


# --- manifest fail-at-parse validation completion (slice 065, D134) ----------------------


@pytest.mark.parametrize(
    "bad_path",
    ["/work", "/", "..", ".", "a/../b", "../x", "x/..", "", "   "],
)
def test_extra_repo_rejects_unsafe_path(bad_path: str) -> None:
    # R1: an authored `ExtraRepo.path` that is absolute, blank, or carries a '.'/'..' segment is a
    # parse-time error naming the offending value.
    with pytest.raises(ValidationError) as exc:
        ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": bad_path})
    assert repr(bad_path) in str(exc.value)


@pytest.mark.parametrize(
    "good_path",
    ["Lib", "lib/vendor", "a/b/c", ".gradle", "weird\\name"],
)
def test_extra_repo_accepts_safe_path(good_path: str) -> None:
    # R1: a non-blank, non-absolute, traversal-free path is accepted verbatim — INCLUDING a
    # multi-segment one (`lib/vendor`), which is exactly where the rule diverges from the
    # single-component `homeOverlays` rule. A leading-dot name and a backslash (a legal Linux
    # filename char, not a separator) are fine.
    repo = ExtraRepo.model_validate({"url": "https://github.com/pvginkel/Lib", "path": good_path})
    assert repo.path == good_path


@pytest.mark.parametrize(
    "bad_cwd",
    ["/work", "/", "..", ".", "a/../b", "../x", "x/..", "", "   "],
)
def test_manifest_rejects_unsafe_cwd(bad_cwd: str) -> None:
    # R1: `cwd` takes the SAME traversal rule as `repos[].path` (one rule, one message shape). An
    # absolute `cwd` composes and launches today (the worker returns it verbatim), so this refuses
    # an input that currently works.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"cwd": bad_cwd})
    assert repr(bad_cwd) in str(exc.value)


@pytest.mark.parametrize("good_cwd", ["Lib", "lib/vendor", "a/b/c", ".gradle"])
def test_manifest_accepts_safe_cwd(good_cwd: str) -> None:
    # R1: a non-blank, non-absolute, traversal-free cwd is accepted verbatim, multi-segment allowed.
    assert Manifest.model_validate({"cwd": good_cwd}).cwd == good_cwd


def test_manifest_absent_cwd_stays_valid() -> None:
    # R1: `cwd` is optional — None means "the controller defaults it to the repo's own directory
    # name". Absent is not blank; only a blank STRING is rejected (covered above).
    assert Manifest.model_validate({}).cwd is None


def test_manifest_rejects_duplicate_repo_path_both_authored() -> None:
    # R3 (requirement 3): two repos landing the same authored path clobber each other on disk, so
    # the duplicate is rejected — across shared and ordinary alike.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/pvginkel/Alpha", "path": "same"},
                    {"url": "https://github.com/pvginkel/Beta", "path": "same", "shared": True},
                ]
            }
        )
    assert repr("same") in str(exc.value)


def test_manifest_rejects_duplicate_repo_path_derived_vs_authored() -> None:
    # R3: the check runs on the EFFECTIVE path — one entry derives `Lib` from its url, the other
    # authors `Lib`, and they collide even though only one wrote the value.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/pvginkel/Lib"},
                    {"url": "https://github.com/other/thing", "path": "Lib"},
                ]
            }
        )
    assert repr("Lib") in str(exc.value)


def test_manifest_rejects_duplicate_repo_path_both_derived() -> None:
    # R3: two urls that derive the same folder (`Lib`) collide with NEITHER entry authoring a path
    # — this is the premise the retired controller test used to pin as valid.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/netide/Lib", "shared": True},
                    {"url": "https://github.com/pvginkel/Lib.git", "shared": True},
                ]
            }
        )
    assert repr("Lib") in str(exc.value)


def test_manifest_rejects_duplicate_repo_path_trailing_slash() -> None:
    # Slice 149 R2: `'same'` and `'same/'` are two spellings of one /work directory, so the dedup
    # compares as a posix path. The message names the offending path AS AUTHORED — the comparison
    # normalizes, the stored value never does.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/pvginkel/Alpha", "path": "same"},
                    {"url": "https://github.com/pvginkel/Beta", "path": "same/"},
                ]
            }
        )
    assert repr("same/") in str(exc.value)


def test_manifest_rejects_duplicate_repo_path_doubled_slash() -> None:
    # R2: doubled interior separators name the one directory too (`lib//vendor` == `lib/vendor`).
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/pvginkel/Alpha", "path": "lib/vendor"},
                    {"url": "https://github.com/pvginkel/Beta", "path": "lib//vendor"},
                ]
            }
        )
    assert repr("lib//vendor") in str(exc.value)


def test_manifest_rejects_duplicate_repo_path_derived_vs_trailing_slash() -> None:
    # R2: a DERIVED path participates in the normalized comparison exactly as an authored one does —
    # `Lib` off the url collides with an authored `Lib/`.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {
                "repos": [
                    {"url": "https://github.com/pvginkel/Lib"},
                    {"url": "https://github.com/other/thing", "path": "Lib/"},
                ]
            }
        )
    assert repr("Lib/") in str(exc.value)


def test_manifest_keeps_repo_path_verbatim_past_the_dedup() -> None:
    # R2: the dedup compares normalized; it never rewrites what is STORED. `path` keeps its authored
    # spelling for the clone destination, repoDirs and shared mounts.
    manifest = Manifest.model_validate(
        {
            "repos": [
                {"url": "https://github.com/pvginkel/Lib", "path": "lib/"},
                {"url": "https://github.com/pvginkel/Other", "path": "vendor//other"},
            ]
        }
    )
    assert [r.path for r in manifest.repos] == ["lib/", "vendor//other"]


def test_manifest_accepts_repo_paths_differing_only_in_whitespace() -> None:
    # R2: only separator spelling collapses. Trailing whitespace is a legal — and distinct — Linux
    # directory name, so `'Lib '` and `'Lib'` stay two paths.
    manifest = Manifest.model_validate(
        {
            "repos": [
                {"url": "https://github.com/pvginkel/Alpha", "path": "Lib"},
                {"url": "https://github.com/pvginkel/Beta", "path": "Lib "},
            ]
        }
    )
    assert [r.path for r in manifest.repos] == ["Lib", "Lib "]


def test_manifest_accepts_repo_paths_differing_only_in_case() -> None:
    # R2: Linux directory names are case-sensitive and the dedup is too — `Lib` and `lib` are two
    # directories. A case-folding comparison would make that pair unauthorable.
    manifest = Manifest.model_validate(
        {
            "repos": [
                {"url": "https://github.com/pvginkel/Alpha", "path": "Lib"},
                {"url": "https://github.com/pvginkel/Beta", "path": "lib"},
            ]
        }
    )
    assert [r.path for r in manifest.repos] == ["Lib", "lib"]


def test_manifest_accepts_distinct_repo_paths() -> None:
    # R3: distinct effective paths are fine (an empty or single-entry `repos` is never a duplicate).
    manifest = Manifest.model_validate(
        {
            "repos": [
                {"url": "https://github.com/pvginkel/Lib"},
                {"url": "https://github.com/pvginkel/Other", "path": "vendor/other"},
            ]
        }
    )
    assert [r.path for r in manifest.repos] == ["Lib", "vendor/other"]


def test_manifest_rejects_duplicate_service_bare_bare() -> None:
    # R3 (requirement 4): two bare-string services with the same effective name are refused.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"services": ["postgres", "postgres"]})
    assert repr("postgres") in str(exc.value)


def test_manifest_rejects_duplicate_service_bare_and_selector() -> None:
    # R3: a bare string and a `{use}` selector resolving to the SAME effective name collide — the
    # effective name is the bare string / `ServiceSelector.use`.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"services": ["minio", {"use": "minio", "expose": [9000]}]})
    assert repr("minio") in str(exc.value)


def test_manifest_accepts_distinct_services() -> None:
    # R3: distinct service names across the two forms are valid.
    manifest = Manifest.model_validate(
        {"services": ["postgres", {"use": "minio", "expose": [9000]}]}
    )
    assert len(manifest.services) == 2


@pytest.mark.parametrize("bad_port", [0, -1, 65536])
def test_manifest_port_rejects_out_of_range_number(bad_port: int) -> None:
    # R3 (requirement 5): a `ports[].port` outside 1-65535 is a parse-time error naming it.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"ports": [{"name": "web", "port": bad_port}]})
    assert repr(bad_port) in str(exc.value)


@pytest.mark.parametrize("edge_port", [1, 65535])
def test_manifest_port_accepts_boundary_numbers(edge_port: int) -> None:
    # R3: the 1 and 65535 boundaries are valid.
    manifest = Manifest.model_validate({"ports": [{"name": "web", "port": edge_port}]})
    assert manifest.ports[0].port == edge_port


@pytest.mark.parametrize("bad_port", [0, -1, 65536])
def test_manifest_service_expose_rejects_out_of_range_number(bad_port: int) -> None:
    # R3: an `expose` number on a service selector reaches the composed Service unfiltered, so it
    # gets the same 1-65535 rule as `ports[].port`.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"services": [{"use": "minio", "expose": [bad_port]}]})
    assert repr(bad_port) in str(exc.value)


@pytest.mark.parametrize("bad_port", [0, -1, 65536])
def test_manifest_toolchain_expose_rejects_out_of_range_number(bad_port: int) -> None:
    # R3: a `tools[].use` selector's `expose` number gets the same 1-65535 rule.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"tools": [{"use": "esp-idf", "expose": [bad_port]}]})
    assert repr(bad_port) in str(exc.value)


def test_reserved_ports_are_44500_to_44599() -> None:
    # The range every consumer reads is the one the rule below refuses, pinned here as numbers.
    assert (RESERVED_PORTS[0], RESERVED_PORTS[-1], len(RESERVED_PORTS)) == (44500, 44599, 100)


def test_https_ports_are_the_end_of_the_reserved_range() -> None:
    # No repository can declare a number that the worker ends HTTPS on, since each of them is in
    # the range the rule refuses.
    assert (HTTPS_PORTS[0], HTTPS_PORTS[-1], len(HTTPS_PORTS)) == (44560, 44599, 40)
    assert set(HTTPS_PORTS) <= set(RESERVED_PORTS)


@pytest.mark.parametrize("own_port", [44500, 44555, 44599])
def test_manifest_port_rejects_kubecoders_own_number(own_port: int) -> None:
    # D134: a declared port is published as it is, so one of KubeCoder's own would put its listener
    # where the repository's program was meant. The error names the number and whose range it is in.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"ports": [{"name": "web", "port": own_port}]})
    assert f"port 'web' {own_port} is in KubeCoder's own range (44500-44599)" in str(exc.value)


@pytest.mark.parametrize("own_port", [44500, 44555, 44599])
def test_manifest_service_expose_rejects_kubecoders_own_number(own_port: int) -> None:
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"services": [{"use": "minio", "expose": [9000, own_port]}]})
    assert (
        f"service 'minio' exposed port {own_port} is in KubeCoder's own range (44500-44599)"
        in str(exc.value)
    )


@pytest.mark.parametrize("own_port", [44500, 44555, 44599])
def test_manifest_toolchain_expose_rejects_kubecoders_own_number(own_port: int) -> None:
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"tools": [{"use": "esp-idf", "expose": [9000, own_port]}]})
    assert (
        f"toolchain 'esp-idf' exposed port {own_port} is in KubeCoder's own range (44500-44599)"
        in str(exc.value)
    )


@pytest.mark.parametrize("port", [44499, 44600, 445])
def test_manifest_accepts_numbers_outside_kubecoders_own_range(port: int) -> None:
    # The range and no more: its two neighbours, and the file share's 445, which is a number of
    # SMB's and stays declarable.
    manifest = Manifest.model_validate(
        {
            "ports": [{"name": "web", "port": port}],
            "services": [{"use": "minio", "expose": [port]}],
            "tools": [{"use": "esp-idf", "expose": [port]}],
        }
    )
    assert manifest.ports[0].port == port


@pytest.mark.parametrize(
    ("type_a", "type_b"),
    [
        ("tcp", "tcp"),  # same number + same protocol under distinct names — the plain collision
        ("tcp", "tcp/udp"),  # tcp/udp occupies BOTH protocols → collides with tcp on the number…
        ("udp", "tcp/udp"),  # …and with udp
        ("http", "https"),  # http and https both derive TCP → collide on one number
    ],
)
def test_manifest_rejects_colliding_port_protocol(type_a: str, type_b: str) -> None:
    # R3 (requirement 6): two ports deriving the same Kubernetes Service port (same number +
    # overlapping L4 protocol) are refused, naming the number. Distinct names, so the
    # name-uniqueness rule is not what fires here.
    ports = [
        {"name": "a", "port": 8080, "type": type_a},
        {"name": "b", "port": 8080, "type": type_b},
    ]
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"ports": ports})
    assert "8080" in str(exc.value)


def test_manifest_accepts_tcp_and_udp_on_one_number() -> None:
    # R3: `tcp:8080` + `udp:8080` occupy DIFFERENT L4 protocols on the same number — legal, exactly
    # what the split-name Service emission exists for.
    manifest = Manifest.model_validate(
        {
            "ports": [
                {"name": "a", "port": 8080, "type": "tcp"},
                {"name": "b", "port": 8080, "type": "udp"},
            ]
        }
    )
    assert [p.type for p in manifest.ports] == [PortType.tcp, PortType.udp]


@pytest.mark.parametrize("bad_key", ["1BAD", "a-b", "", "has space"])
def test_manifest_rejects_non_posix_secret_key(bad_key: str) -> None:
    # R3 (requirement 7): a `secrets` key becomes an env-var name on the dev container, so a
    # non-POSIX key is a parse-time error naming it.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"secrets": {bad_key: "catalog-key"}})
    assert repr(bad_key) in str(exc.value)


@pytest.mark.parametrize("good_key", ["FOO", "_x", "A1_B"])
def test_manifest_accepts_posix_secret_key(good_key: str) -> None:
    # R3: a well-formed POSIX env-var name is accepted.
    manifest = Manifest.model_validate({"secrets": {good_key: "catalog-key"}})
    assert manifest.secrets[good_key] == "catalog-key"


def test_manifest_secrets_validator_uses_the_shared_name_predicate() -> None:
    # R3: like `env` (EN-15), the secrets rule IS the exported `is_valid_env_var_name` predicate, so
    # the controller's guard rejects exactly what a manifest would. UNLIKE `env`, a platform-owned
    # name is NOT rejected here — a secret key is author-chosen, not platform-scoped (D134 wording).
    assert not is_valid_env_var_name("a-b")
    with pytest.raises(ValidationError):
        Manifest.model_validate({"secrets": {"a-b": "k"}})
    assert Manifest.model_validate({"secrets": {"HOME": "k"}}).secrets["HOME"] == "k"


def test_manifest_secret_files_reads_its_camel_case_key_and_defaults_empty() -> None:
    assert Manifest.model_validate({}).secret_files == []
    manifest = Manifest.model_validate({"secretFiles": ["ansible-vault-password", "other-key"]})
    assert manifest.secret_files == ["ansible-vault-password", "other-key"]


def test_manifest_rejects_a_duplicate_secret_files_key() -> None:
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate({"secretFiles": ["vault-key", "vault-key"]})
    assert "duplicate secretFiles key 'vault-key'" in str(exc.value)


def test_manifest_rejects_a_secret_files_key_also_named_as_a_secrets_value() -> None:
    # A catalog key is delivered as a file or as the env's own variable, never both: the overlap is
    # refused at parse rather than resolved either way.
    with pytest.raises(ValidationError) as exc:
        Manifest.model_validate(
            {"secrets": {"VAULT": "vault-key"}, "secretFiles": ["other-key", "vault-key"]}
        )
    assert "'vault-key'" in str(exc.value)
    assert "'other-key'" not in str(exc.value)


def test_manifest_secret_files_are_compared_with_secrets_values_not_names() -> None:
    manifest = Manifest.model_validate(
        {"secrets": {"VAULT": "other-key"}, "secretFiles": ["VAULT"]}
    )
    assert manifest.secret_files == ["VAULT"]


def test_manifest_empty_collections_stay_valid() -> None:
    # R1/R3: empty is never a duplicate or a bad value.
    manifest = Manifest.model_validate({"services": [], "ports": [], "secrets": {}, "repos": []})
    assert manifest.services == []
    assert manifest.ports == []
    assert manifest.secrets == {}
    assert manifest.repos == []


@pytest.mark.parametrize(
    ("port_type", "expected"),
    [
        (PortType.http, ("TCP",)),
        (PortType.https, ("TCP",)),
        (PortType.tcp, ("TCP",)),
        (PortType.udp, ("UDP",)),
        (PortType.tcp_udp, ("TCP", "UDP")),
    ],
)
def test_port_type_l4_protocols(port_type: PortType, expected: tuple[str, ...]) -> None:
    # R3: the exported PortType -> L4 mapping task 02 consumes instead of restating. `tcp/udp`
    # yields TCP BEFORE UDP — the controller emits `<base>-tcp` before `<base>-udp`, and that order
    # is load-bearing (asserted controller-side).
    assert port_type_l4_protocols(port_type) == expected


def test_visible_name_key_orders_case_insensitively_and_naturally() -> None:
    # The shared name order: case-folded, digit runs as numbers, a prefix before its extensions, a
    # digit run beside a non-digit falling back to the folded text, and a raw-label tie-break that
    # makes the order total (`repo` arrives before `Repo` and still sorts after it).
    scrambled = ["Zed", "envx", "env10", "repo", "env", "Repo", "env2", "aRepo"]
    assert sorted(scrambled, key=visible_name_key) == [
        "aRepo",
        "env",
        "env2",
        "env10",
        "envx",
        "Repo",
        "repo",
        "Zed",
    ]


@pytest.mark.parametrize("kind", [DeadWeightKind.shadowed, DeadWeightKind.orphaned])
def test_dead_weight_copy_round_trips_camel_case(kind: DeadWeightKind) -> None:
    # SC-02 / 103 CT-05: `DeadWeightCopy` SURVIVES the retirement of the
    # `Environment.dead_weight_copies` field — the dead-weight detector's return element, which the
    # store turns into an issue entry and the cleanup service consumes to remove each copy. Off the
    # `Environment`, and on the wire only in the cleanup's reply (223).
    copy = DeadWeightCopy(kind=kind, repo="Lib", location="/zpool-dev/slug/work/Lib")
    wire = copy.model_dump(by_alias=True)
    assert wire == {"kind": kind.value, "repo": "Lib", "location": "/zpool-dev/slug/work/Lib"}
    assert DeadWeightCopy.model_validate(wire) == copy


def test_repo_cleanup_result_is_the_environment_plus_the_removed_copies() -> None:
    # 223: the cleanup's `200` keeps every `Environment` key where it was — the bot re-renders its
    # notification from it — and adds one member naming the copies the call removed.
    env = _sample_environment()
    removed = DeadWeightCopy(kind=DeadWeightKind.orphaned, repo="netide/Thing", location="thing")
    result = RepoCleanupResult(**dict(env), removed_copies=[removed])
    wire = result.model_dump(mode="json", by_alias=True)
    assert {k: v for k, v in wire.items() if k != "removedCopies"} == env.model_dump(
        mode="json", by_alias=True
    )
    assert wire["removedCopies"] == [
        {"kind": "orphaned", "repo": "netide/Thing", "location": "thing"}
    ]
    assert RepoCleanupResult.model_validate(wire) == result


def test_repo_cleanup_result_requires_the_removed_copies() -> None:
    # Required, never defaulted (D170): a body without the member is not this route's reply.
    env_wire = _sample_environment().model_dump(mode="json", by_alias=True)
    with pytest.raises(ValidationError):
        RepoCleanupResult.model_validate(env_wire)


def test_env_wait_outcome_header_and_values() -> None:
    # 223: the header a held create/start/reset/restart answers with, and its two values.
    assert ENV_WAIT_OUTCOME_HEADER == "KubeCoder-Wait"
    assert [outcome.value for outcome in EnvWaitOutcome] == ["answered", "not-answered"]


def test_dead_weight_kind_values() -> None:
    # SC-02 / 103 CT-05: `DeadWeightKind` survives too — it is `DeadWeightCopy.kind`'s type, and the
    # cleanup service branches on it to pick the removal it performs. The two values are unchanged.
    assert DeadWeightKind.shadowed.value == "shadowed"
    assert DeadWeightKind.orphaned.value == "orphaned"


# --- slice 103: the advisories the issue channel replaced are RETIRED --------------------
#
# The channel (D165) absorbed three advisory fields, and the no-tombstones rule says they are
# deleted rather than deprecated alongside it. These tests are the proof that the break is a real
# deletion and not a field the models quietly ignore.


def test_environment_wire_shape_drops_the_retired_advisories() -> None:
    # 103 CT-04/CT-06/CT-09: the retired keys are ABSENT from the serialized snapshot — not present
    # and null, which is what a half-done retirement would leave. Asserted on the wire dict because
    # the wire shape is what consumers bind to.
    wire = _sample_environment().model_dump(by_alias=True)
    for key in ("lastError", "deadWeightCopies"):
        assert key not in wire, f"{key} is still on the Environment wire shape"
    # …and what replaced them is present in their stead
    assert wire["issues"] == []
    assert wire["cleanupPending"] is False


def test_pod_info_wire_shape_drops_the_retired_restart_advisory() -> None:
    # 103 CT-06: same, one level down — `restart` is gone from the pod block while the plain
    # `restartCount` stays.
    wire = PodInfo(phase="Running", ready=True, restart_count=3).model_dump(by_alias=True)
    assert "restart" not in wire
    assert wire["restartCount"] == 3


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("lastError", {"type": "internal", "title": "boom", "time": "2026-06-16T18:24:55Z"}),
        ("deadWeightCopies", [{"kind": "shadowed", "repo": "Lib", "location": "work/Lib"}]),
    ],
)
def test_environment_rejects_a_retired_advisory_key(key: str, value: object) -> None:
    # 103 CT-07: THE proof that this was a clean break. `CamelModel` is extra="forbid", so a payload
    # from a stale producer still sending a retired key is REJECTED loudly rather than silently
    # dropped on the floor — a silent ignore would let a half-migrated producer look healthy.
    wire = _sample_environment().model_dump(by_alias=True)
    wire[key] = value
    with pytest.raises(ValidationError):
        Environment.model_validate(wire)


def test_pod_info_rejects_the_retired_restart_key() -> None:
    # 103 CT-07: the same rejection for the nested advisory. 111 narrowed D165's rule to
    # ADVISORIES — pod facts may sit on `PodInfo`, and `restartReason`/`restartExitCode` do — but
    # the narrowing re-admits neither the nested shape nor the model behind it: a producer sending
    # the old `restart` object is still rejected, not quietly re-mapped onto the flat pair.
    with pytest.raises(ValidationError):
        PodInfo.model_validate(
            {"phase": "Running", "ready": True, "restart": {"reason": "OOMKilled"}}
        )


@pytest.mark.parametrize("name", ["ErrorInfo", "PodRestart", "RepoCleanupRequest"])
def test_the_retired_models_are_gone_from_the_package(name: str) -> None:
    # 103 CT-05/CT-09/CT-23: the models behind the retired fields are deleted OUTRIGHT — gone from
    # the module, from the `__init__` re-exports and from `__all__`, with nothing left at the old
    # import path. `ErrorInfo` lost its last holder when the controller's stored error became the
    # issue list; `PodRestart` and `RepoCleanupRequest` lost theirs with the field and the endpoint
    # body. Contrast the two survivors pinned directly above. `PodRestart` stays gone through 111's
    # narrowing of D165: the reason and exit code came back as two flat scalars on `PodInfo`, which
    # is the narrowing's whole content — no nested model, no re-export at the old import path.
    import kubecoder_contracts

    assert not hasattr(kubecoder_contracts, name)
    assert name not in kubecoder_contracts.__all__


# --- project.yaml build-unit manifest (slice 074, D148) ----------------------------------


def _sample_project_manifest_raw() -> dict[str, object]:
    # A representative project.yaml: root carries the repo's description, the others only the
    # verbs a listing does not read.
    return {
        "projects": {
            "root": {
                "description": "The KubeCoder monorepo",
                "jenkins": "KubeCoder/KubeCoder",
                "setup": "poetry install --no-interaction",
            },
            "frontend": {
                "setup": "pnpm install --frozen-lockfile --config.confirmModulesPurge=false",
                "build": "pnpm build-fast",
                "test": "pnpm exec playwright test",
                "lint": "pnpm lint",
            },
            "backend": {
                "setup": [
                    "poetry install --no-interaction",
                    "poetry run pytest --co -q",
                    "poetry run cli prepare",
                ],
                "test": "poetry run pytest .",
                "lint": "poetry run check",
            },
        },
        "autopatch": {"cycle": "2w"},
    }


def test_project_manifest_reads_each_components_description_and_cwd() -> None:
    # A full file parses: a listing row reads each component's key, description and cwd, and the
    # model round-trips through model_dump.
    pm = ProjectManifest.model_validate(_sample_project_manifest_raw())
    assert list(pm.projects) == ["root", "frontend", "backend"]
    assert pm.projects["root"] == ProjectComponent(description="The KubeCoder monorepo")
    assert pm.projects["frontend"] == ProjectComponent()
    assert ProjectManifest.model_validate(pm.model_dump()) == pm


def test_project_component_description_and_cwd_default_to_none() -> None:
    # The reader resolves cwd's default (the component key; root = repo root); the contract
    # stores it verbatim.
    assert ProjectComponent.model_validate({}) == ProjectComponent(description=None, cwd=None)
    assert ProjectComponent.model_validate({"cwd": "services/api"}).cwd == "services/api"


def test_project_manifest_ignores_every_key_a_listing_does_not_read() -> None:
    # Only the worker's Go reader validates the rest of the file: the listing neither checks nor
    # keeps the verbs, jenkins, autopatch, or a key nothing knows.
    pm = ProjectManifest.model_validate(
        {
            "projects": {"root": {"build": 42, "jenkins": ["x"], "deploy": "x", "path": "y"}},
            "autopatch": {"cycle": "soon", "bogus": 1},
            "autopatchz": None,
        }
    )
    assert pm.model_dump() == {"projects": {"root": {"description": None, "cwd": None}}}


def test_project_manifest_is_lenient_when_empty() -> None:
    assert ProjectManifest.model_validate({}).projects == {}


def test_project_manifest_null_projects_and_components_are_empty() -> None:
    # A null `projects:` is no components; a null component is one with no fields.
    assert ProjectManifest.model_validate({"projects": None}).projects == {}
    pm = ProjectManifest.model_validate({"projects": {"docs": None}})
    assert pm.projects == {"docs": ProjectComponent()}


# --- Remote project-command wire shapes (slice 076, D152) -------------------------------


def test_project_view_round_trips_camel_case() -> None:
    # The list-view row serializes by_alias (all single-word fields stay verbatim) and parses back
    # from the camelCase wire form; description is optional and present here.
    view = ProjectView(
        project="backend", description="the API backend", cwd="services/api", repo="DesignAssistant"
    )
    wire = view.model_dump(by_alias=True)
    assert wire == {
        "project": "backend",
        "description": "the API backend",
        "cwd": "services/api",
        "repo": "DesignAssistant",
    }
    assert ProjectView.model_validate(wire) == view


def test_project_view_description_optional_defaults_to_none() -> None:
    # description is the sole optional field; absent = None and the other three are required.
    view = ProjectView.model_validate({"project": "root", "cwd": ".", "repo": "DesignAssistant"})
    assert view.description is None
    with pytest.raises(ValidationError):
        ProjectView.model_validate({"project": "root", "cwd": "."})  # missing repo


def test_project_view_rejects_unknown_key() -> None:
    # extra="forbid" (CamelModel) rejects an unknown key, never silently drops it.
    with pytest.raises(ValidationError):
        ProjectView.model_validate(
            {"project": "root", "cwd": ".", "repo": "r", "path": "services/api"}
        )


def test_project_list_response_nests_views_and_defaults_empty() -> None:
    # The env-wide list nests ProjectView rows; `projects` defaults to [] (empty env) and
    # round-trips by_alias.
    assert ProjectListResponse().projects == []
    resp = ProjectListResponse(
        projects=[ProjectView(project="root", cwd=".", repo="DesignAssistant")]
    )
    wire = resp.model_dump(by_alias=True)
    assert wire == {
        "projects": [
            {"project": "root", "description": None, "cwd": ".", "repo": "DesignAssistant"}
        ]
    }
    assert ProjectListResponse.model_validate(wire) == resp


def test_project_command_request_selector_optional() -> None:
    # The input body's `project` selector is optional; absent = all components in all repos.
    assert ProjectCommandRequest().project is None
    assert ProjectCommandRequest(project="backend").project == "backend"
    assert ProjectCommandRequest.model_validate({"project": "backend"}).project == "backend"


def test_project_command_result_exit_code_camel_alias() -> None:
    # The result's exit_code field serializes to the camelCase `exitCode` wire name; ok/output stay
    # verbatim. A failing command is data: ok=false with a nonzero exitCode round-trips.
    failed = ProjectCommandResult(
        ok=False, exit_code=2, output="[fail] backend test: 1 failed", nothing_ran=False
    )
    wire = failed.model_dump(by_alias=True)
    assert wire == {
        "ok": False,
        "exitCode": 2,
        "output": "[fail] backend test: 1 failed",
        "nothingRan": False,
    }
    assert ProjectCommandResult.model_validate(wire) == failed
    # Parses from the camelCase wire form (populate_by_name is on, but the wire uses the alias).
    parsed = ProjectCommandResult.model_validate(
        {"ok": True, "exitCode": 0, "output": "[ ok ] backend build", "nothingRan": False}
    )
    assert parsed.exit_code == 0 and parsed.ok is True and parsed.nothing_ran is False


def test_project_command_result_nothing_ran_camel_alias() -> None:
    # A run where nothing ran is data too: nothing_ran serializes to the camelCase `nothingRan`.
    skipped = ProjectCommandResult(
        ok=False, exit_code=3, output="root: no test statements — skipped\n", nothing_ran=True
    )
    wire = skipped.model_dump(by_alias=True)
    assert wire == {
        "ok": False,
        "exitCode": 3,
        "output": "root: no test statements — skipped\n",
        "nothingRan": True,
    }
    assert ProjectCommandResult.model_validate(wire) == skipped


@pytest.mark.parametrize("missing", ["ok", "exitCode", "output", "nothingRan"])
def test_project_command_result_requires_all_fields(missing: str) -> None:
    # Every field is required (D170: no optional-with-default on the wire).
    wire = {"ok": True, "exitCode": 0, "output": "[ ok ] backend build", "nothingRan": False}
    del wire[missing]
    with pytest.raises(ValidationError):
        ProjectCommandResult.model_validate(wire)


# --- timers (slice 227) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-09-20T09:00:00Z", datetime(2026, 9, 20, 9, 0, tzinfo=UTC)),
        ("2026-09-20T11:00:00+02:00", datetime(2026, 9, 20, 9, 0, tzinfo=UTC)),
    ],
)
def test_a_timer_request_takes_at_as_a_date_time_with_an_offset(
    raw: str, expected: datetime
) -> None:
    body = {"title": "t", "prompt": "p", "at": raw}
    assert CreateEnvironmentTimerRequest.model_validate(body).at == expected
    assert CreateTimerRequest.model_validate({**body, "repo": "o/N"}).at == expected


@pytest.mark.parametrize(
    "raw",
    ["2026-09-20T09:00:00", "2026-09-20", 1789894800, "1789894800", "tomorrow"],
    ids=["no-offset", "date-only", "unix-number", "unix-string", "prose"],
)
def test_a_timer_request_refuses_an_at_that_is_not_an_rfc3339_instant(raw: object) -> None:
    # pydantic's own datetime would read a number, or a numeric string, as a unix timestamp.
    with pytest.raises(ValidationError):
        CreateEnvironmentTimerRequest.model_validate({"title": "t", "prompt": "p", "at": raw})


def test_the_env_family_request_names_no_repo() -> None:
    # The env family resolves the project from the env's record; a body naming one is refused.
    with pytest.raises(ValidationError):
        CreateEnvironmentTimerRequest.model_validate(
            {"title": "t", "prompt": "p", "cron": "0 3 * * *", "repo": "o/N"}
        )
    with pytest.raises(ValidationError):
        CreateTimerRequest.model_validate({"title": "t", "prompt": "p", "cron": "0 3 * * *"})


def test_a_timer_serialises_camel_case_with_its_nulls_present() -> None:
    at = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
    timer = Timer(
        timer_id="3f9a1c2e",
        repo="KubeCoderApp/KubeCoder",
        title="Nightly triage",
        prompt="Triage.",
        cron="0 3 * * *",
        timezone="Europe/Amsterdam",
        created_at=at,
        running=TimerRunning(scheduled_for=at, started_at=at, started_environment=True),
        last_failure=TimerFailure(
            scheduled_for=at,
            started_at=at,
            ended_at=at,
            outcome=TimerFailureOutcome.skipped,
            reason=TimerFailureReason.no_capacity,
            judged=[TimerJudgedEnvironment(env_id="e-1", detail="stopped")],
        ),
        last_forced_stop=TimerForcedStop(stopped_at=at, env_id="e-1", sessions_ended=None),
        failed_runs=None,
        retry_at=None,
        in_error=False,
    )
    wire = timer.model_dump(mode="json", by_alias=True)
    assert wire["timerId"] == "3f9a1c2e"
    assert (wire["at"], wire["nextRunAt"], wire["lastSuccess"]) == (None, None, None)
    assert wire["running"] == {
        "scheduledFor": "2026-09-18T08:00:00Z",
        "startedAt": "2026-09-18T08:00:00Z",
        "envId": None,
        "sessionName": None,
        "startedEnvironment": True,
        # Slice 240: null unless the run waits for an environment slot.
        "queuedUntil": None,
    }
    assert wire["lastFailure"]["outcome"] == "skipped"
    assert wire["lastFailure"]["reason"] == "no-capacity"
    assert wire["lastFailure"]["judged"] == [{"envId": "e-1", "detail": "stopped"}]
    # Slice 240: a forced stop whose sessions could not be listed keeps its null present.
    assert wire["lastForcedStop"] == {
        "stoppedAt": "2026-09-18T08:00:00Z",
        "envId": "e-1",
        "sessionsEnded": None,
    }
    # Slice 255: a timer outside a retry cycle keeps the three fields present.
    assert (wire["failedRuns"], wire["retryAt"], wire["inError"]) == (None, None, False)
    assert Timer.model_validate(wire) == timer


def test_a_timers_retry_state_is_required_and_rides_camel_case() -> None:
    # Slice 255 (V11): `failedRuns`, `retryAt` and `inError` are required, never defaulted — a
    # body that leaves one out is refused — and null / false where they do not apply.
    body = {
        "timerId": "3f9a1c2e",
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Digest",
        "prompt": "Digest.",
        "at": "2026-11-12T09:00:00Z",
        "timezone": "Europe/Amsterdam",
        "createdAt": "2026-11-12T08:00:00Z",
        "nextRunAt": "2026-11-12T10:00:00Z",
        "lastScheduledFor": "2026-11-12T09:00:00Z",
        "lastForcedStop": None,
        "failedRuns": 1,
        "retryAt": "2026-11-12T10:00:00Z",
        "inError": False,
    }
    timer = Timer.model_validate(body)
    assert (timer.failed_runs, timer.retry_at, timer.in_error) == (
        1,
        datetime(2026, 11, 12, 10, 0, tzinfo=UTC),
        False,
    )
    wire = timer.model_dump(mode="json", by_alias=True)
    assert (wire["failedRuns"], wire["retryAt"], wire["inError"]) == (
        1,
        "2026-11-12T10:00:00Z",
        False,
    )
    for name in ("failedRuns", "retryAt", "inError"):
        with pytest.raises(ValidationError):
            Timer.model_validate({k: v for k, v in body.items() if k != name})


def test_a_timer_log_names_its_record_and_keeps_a_null_log_present() -> None:
    at = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
    log = TimerLog(record=TimerLogRecord.failure, started_at=at, ended_at=at)
    wire = log.model_dump(mode="json", by_alias=True)
    assert wire == {
        "record": "failure",
        "startedAt": "2026-09-18T08:00:00Z",
        "endedAt": "2026-09-18T08:00:00Z",
        "lines": None,
    }
    assert TimerLog.model_validate({**wire, "lines": ["a", ""]}).lines == ["a", ""]
    assert {r.value for r in TimerLogRecord} == {"success", "failure"}


def test_a_prompt_run_request_names_a_repo_and_a_prompt_and_nothing_to_steer_the_session() -> None:
    wire = {
        "repo": "KubeCoderApp/KubeCoder",
        "prompt": "Go.",
        "model": "opus",
        "reasoningEffort": "high",
        "webhookUrl": "https://hooks.example/runs",
    }
    request = CreatePromptRunRequest.model_validate(wire)
    assert (request.model, request.reasoning_effort) == ("opus", "high")
    assert request.webhook_url == "https://hooks.example/runs"
    bare = CreatePromptRunRequest.model_validate({"repo": "o/n", "prompt": "Go."})
    assert (bare.model, bare.reasoning_effort, bare.webhook_url) == (None, None, None)
    for extra in ({"envId": "e-1"}, {"sessionName": "claude-1"}):
        with pytest.raises(ValidationError):
            CreatePromptRunRequest.model_validate({**wire, **extra})
    accepted = PromptRunAccepted(run_id="0f1e2d3c4b5a6978")
    assert accepted.model_dump(mode="json", by_alias=True) == {"runId": "0f1e2d3c4b5a6978"}


def test_a_prompt_run_outcome_carries_exactly_one_record_and_keeps_its_nulls_present() -> None:
    at = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
    failure = TimerFailure(
        scheduled_for=at,
        started_at=at,
        ended_at=at,
        outcome=TimerFailureOutcome.skipped,
        reason=TimerFailureReason.no_environment,
    )
    outcome = PromptRunOutcome(run_id="0f1e2d3c4b5a6978", repo="o/n", failure=failure)
    wire = outcome.model_dump(mode="json", by_alias=True)
    assert set(wire) == {"runId", "repo", "success", "failure", "log"}
    assert (wire["success"], wire["log"]) == (None, None)
    assert (wire["failure"]["outcome"], wire["failure"]["reason"]) == ("skipped", "no-environment")
    assert PromptRunOutcome.model_validate(wire) == outcome
    success = TimerSuccess(
        scheduled_for=at,
        started_at=at,
        ended_at=at,
        env_id="e-1",
        session_name="claude-1",
        result="done",
        conversation_id="0f5c2a9e",
    )
    ok = PromptRunOutcome(run_id="0f1e2d3c4b5a6978", repo="o/n", success=success, log=["a"])
    assert ok.model_dump(mode="json", by_alias=True)["success"]["conversationId"] == "0f5c2a9e"
    for records in ({}, {"success": success, "failure": failure}):
        with pytest.raises(ValidationError, match="exactly one of success / failure"):
            PromptRunOutcome(run_id="0f1e2d3c4b5a6978", repo="o/n", **records)


# --- the subscription's usage (slice 251) -----------------------------------------------------


def test_usage_reading_serialises_camel_case_with_its_reason_present() -> None:
    reading = UsageReading(
        taken_at=datetime(2026, 10, 26, 19, 51, 20, tzinfo=UTC),
        stale=False,
        stale_reason=None,
        windows=[
            UsageWindow(
                window=UsageWindowName.five_hour,
                share=0.08,
                resets_at=datetime(2026, 10, 26, 21, tzinfo=UTC),
            )
        ],
        answer={"five_hour": {"utilization": 8.0, "locked_reason": None}, "limits": []},
    )
    wire = reading.model_dump(mode="json", by_alias=True)
    assert wire == {
        "takenAt": "2026-10-26T19:51:20Z",
        "stale": False,
        "staleReason": None,
        "windows": [{"window": "five_hour", "share": 0.08, "resetsAt": "2026-10-26T21:00:00Z"}],
        # The endpoint's own keys: opaque, so no alias touches them and a null entry stays.
        "answer": {"five_hour": {"utilization": 8.0, "locked_reason": None}, "limits": []},
    }
    assert UsageReading.model_validate(wire) == reading


def test_usage_reading_with_no_reading_yet_round_trips() -> None:
    wire = {
        "takenAt": None,
        "stale": True,
        "staleReason": "no-reading-yet",
        "windows": [],
        "answer": None,
    }
    assert UsageReading.model_validate(wire).model_dump(mode="json", by_alias=True) == wire
    # Present-but-null, never left out.
    del wire["answer"]
    with pytest.raises(ValidationError, match="answer"):
        UsageReading.model_validate(wire)


@pytest.mark.parametrize("answer", [[], "text", 1], ids=["list", "string", "number"])
def test_a_usage_reading_s_answer_is_an_object(answer: Any) -> None:
    with pytest.raises(ValidationError, match="answer"):
        UsageReading(
            taken_at=None,
            stale=True,
            stale_reason=UsageStaleReason.endpoint_error,
            windows=[],
            answer=answer,
        )


@pytest.mark.parametrize(
    ("stale", "reason"), [(True, None), (False, UsageStaleReason.rate_limited)]
)
def test_usage_reading_carries_a_reason_exactly_when_stale(
    stale: bool, reason: UsageStaleReason | None
) -> None:
    with pytest.raises(ValidationError, match="exactly when the reading is stale"):
        UsageReading(taken_at=None, stale=stale, stale_reason=reason, windows=[], answer=None)


def test_usage_vocabularies_are_closed() -> None:
    assert [w.value for w in UsageWindowName] == ["five_hour", "seven_day"]
    assert [r.value for r in UsageStaleReason] == [
        "no-reading-yet",
        "no-credential",
        "token-expired",
        "token-rejected",
        "rate-limited",
        "endpoint-error",
    ]
    with pytest.raises(ValidationError):
        UsageWindow.model_validate(
            {"window": "seven_day_opus", "share": 0.1, "resetsAt": "2026-10-29T10:00:00Z"}
        )
    with pytest.raises(ValidationError, match="staleReason"):
        UsageReading.model_validate(
            {
                "takenAt": None,
                "stale": True,
                "staleReason": "unknown",
                "windows": [],
                "answer": None,
            }
        )


def test_usage_window_carries_no_status() -> None:
    with pytest.raises(ValidationError):
        UsageWindow.model_validate(
            {
                "window": "five_hour",
                "share": 0.08,
                "resetsAt": "2026-10-26T21:00:00Z",
                "severity": "normal",
            }
        )


def test_a_composed_image_names_its_carrier_by_kind_and_name() -> None:
    # Slice 253: one row for a container and for an image volume, told apart by `kind`; the name is
    # the carrier's own, never a container field holding a volume's name.
    row = ComposedImage.model_validate(
        {"kind": "image-volume", "name": "home-local", "image": "registry:5000/local-home:latest"}
    )
    assert row.kind is ImageCarrierKind.image_volume
    assert row.model_dump(by_alias=True, mode="json") == {
        "kind": "image-volume",
        "name": "home-local",
        "image": "registry:5000/local-home:latest",
    }
    assert {kind.value for kind in ImageCarrierKind} == {"container", "image-volume"}

    with pytest.raises(ValidationError) as exc:
        ComposedImage.model_validate({})
    assert sorted(e["loc"] for e in exc.value.errors()) == [("image",), ("kind",), ("name",)]
    with pytest.raises(ValidationError):
        ComposedImage.model_validate({"kind": "volume", "name": "home-local", "image": "x:1"})
    with pytest.raises(ValidationError):
        ComposedImage.model_validate({"container": "dev", "image": "registry:5000/dev:latest"})


def test_image_drift_lists_the_same_row_in_stale_and_unchecked() -> None:
    drift = ImageDrift.model_validate(
        {
            "stale": [{"kind": "container", "name": "dev", "image": "registry:5000/dev:latest"}],
            "unchecked": [
                {
                    "kind": "image-volume",
                    "name": "home-local",
                    "image": "registry:5000/local-home:latest",
                }
            ],
        }
    )
    assert [type(row) for row in (*drift.stale, *drift.unchecked)] == [ComposedImage] * 2
    with pytest.raises(ValidationError):
        ImageDrift.model_validate({"stale": [], "unchecked": ["samba"]})
