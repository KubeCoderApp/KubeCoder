#!/usr/bin/env python3
"""Wire contracts → Go + TypeScript codegen emitter (slice 001, D067; slice 186).

Projects the worker's ``kubecoder_contracts`` subset into a normalized JSON Schema and
a set of fully-populated golden wire fixtures, both written into the committed Go
``contracts`` package directory. The schema is the true input to the pinned
``go-jsonschema`` generator; the fixtures back the Go round-trip wire-fidelity test. A CI
drift gate re-runs this emitter + the generator and fails the build on any diff, so the
Go side can never drift from the Python source of truth.

One run also writes the SECOND projection (slice 186): the committed TypeScript declarations
the two VS Code extensions consume — ONE projection, emitted byte-identically into each directory
``default_typescript_output_dirs()`` names (slice 181). That path shares only the serialization
view — its own roots (``TS_ROOT_MODELS``), no normalization, no intermediate schema, no
third-party generator, and no ``node_modules``. See ``typescript.py``.

The schema is a NORMALIZED PROJECTION, not a verbatim ``model_json_schema`` dump (D067):
``ProblemType`` is merged in (it is unreachable transitively because ``Problem.type`` is
``str``), nullables are collapsed (``anyOf:[X,{null}]`` → ``X``), and ``Problem`` is closed
(``additionalProperties: false``). See ``normalize.py``.

Reproduce the generated Go from the committed schema (pinned, run from ``worker/``):

    go install github.com/atombender/go-jsonschema@v0.22.0
    go-jsonschema --only-models --tags json -p contracts \\
        -o internal/contracts/contracts_gen.go internal/contracts/contracts.schema.json

Usage:
    uv run --no-sync python -m tools.contracts_codegen          # write into the repo
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import BaseModel, TypeAdapter
from pydantic.json_schema import models_json_schema

from kubecoder_contracts import (
    HTTPS_PORTS,
    RESERVED_PORTS,
    AgentNotificationForward,
    CapacityView,
    ClientEnrollmentStatus,
    ClientEnrollmentTicket,
    CreateEnvironmentRequest,
    EditorState,
    EditorStatus,
    EditorToken,
    EnrollClientRequest,
    EnvActivity,
    Environment,
    EnvironmentGone,
    EnvironmentListResponse,
    EnvironmentSessions,
    ExposedPort,
    GithubLevel,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    HeadlessStatus,
    HeldCertificate,
    HttpsCertificate,
    HttpsState,
    HttpsStatus,
    InstructionSection,
    ListResponse,
    LogEvent,
    MessageEvent,
    NotificationKind,
    NudgeExclusion,
    Port,
    PortType,
    Problem,
    ProblemType,
    ProjectCommandRequest,
    ProjectCommandResult,
    ReadyStep,
    ReadyzReport,
    RenameEnvironmentRequest,
    RepoItem,
    ResultEvent,
    RuntimeState,
    ScoredRepoItem,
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
    SshdHostIdentity,
    SshdState,
    SshdStatus,
    StatusSnapshot,
    StepStatus,
    Timer,
    TimerGone,
    TunnelState,
    TunnelStatus,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerHttpsPort,
    WorkerKubeconfig,
    WorkerPreamble,
    WorkerService,
    WorkerSshd,
    WorkerStatus,
    tool_definitions,
)

from .normalize import close_problem, collapse_nullables
from .typescript import render_declarations

# The worker REST/input/SSE roots whose closure defines the worker contract subset.
# `models_json_schema` over these yields the def closure; ProblemType is merged in
# separately (it is unreachable as a field type — Problem.type is `str`).
ROOT_MODELS: tuple[type[BaseModel], ...] = (
    ReadyzReport,
    TunnelStatus,
    SshdStatus,
    SshdHostIdentity,
    EditorToken,
    HttpsCertificate,
    WorkerStatus,
    WorkerEnvConfig,
    Problem,
    RuntimeState,
    SessionView,
    SessionListResponse,
    SessionOpResult,
    SessionStartRequest,
    SessionCwdsResponse,
    StatusSnapshot,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    LogEvent,
    MessageEvent,
    ResultEvent,
    SessionLogResponse,
    AgentNotificationForward,
    ProjectCommandRequest,
    ProjectCommandResult,
)

# The root the generator walks from; a top-level `$ref` makes go-jsonschema emit every def.
SCHEMA_ROOT_REF = "#/$defs/WorkerStatus"

# The extension-facing roots whose closure defines the TypeScript projection (slice 186), read by
# BOTH consumers: one projection, emitted byte-identically into every directory
# `default_typescript_output_dirs()` names (slice 181). Deliberately NOT ROOT_MODELS —
# `Environment` and the rest of surface ① are controller-side and outside the worker subset — and
# the closure is the full transitive one, unpruned: the members either extension happens to read
# today are not what scopes it. The desktop extension is what carries the controller-side half
# here — the envelopes it fetches through (the fleet's own, which also names what the controller
# could not project, and the generic `items` one), the fleet stream's departure frame, capacity,
# repo discovery, the tunnel status, the session bodies, the enrollment handshake, and the timer
# with its stream departure frame.
TS_ROOT_MODELS: tuple[type[BaseModel], ...] = (
    EnvironmentListResponse,
    ListResponse[RepoItem],
    ListResponse[ScoredRepoItem],
    Environment,
    EnvironmentGone,
    EnvironmentSessions,
    CreateEnvironmentRequest,
    RenameEnvironmentRequest,
    CapacityView,
    TunnelStatus,
    SessionListResponse,
    SessionView,
    SessionStartRequest,
    SessionOpResult,
    SessionCwdsResponse,
    EnrollClientRequest,
    ClientEnrollmentTicket,
    ClientEnrollmentStatus,
    Timer,
    TimerGone,
    Problem,
    WorkerEnvConfig,
)

# Fully-populated instances of every worker contract MODEL type (enums need no fixture).
# Each field carries a NON-ZERO value so `omitempty` never drops it on the Go remarshal —
# that is what makes the round-trip byte-equality exercise tag + type fidelity. The enum
# fixtures use the non-trivial slugs (`in-progress`, `login_required`, a ProblemType kebab
# slug, a GithubLevel slug) so enum-identifier synthesis is proven on the wire.
_DT = "2026-06-19T12:34:56Z"
# fmt: off
_HOST_KEY_PEM = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEA\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
# fmt: on
# No PEM but its shape, lines that each end in a newline: a made-up key reads as a real one to a
# scan for secrets.
_HTTPS_KEY = "the key's first line\nits second line\n"
_HTTPS_CHAIN = "the first certificate\nthe second certificate\n"
_HELD_CERTIFICATE = HeldCertificate(
    host="ns-proj-abc123.home",
    not_after=_DT,  # type: ignore[arg-type]
    root="3f9a1c2b5d7e9f0a1b2c3d4e5f60718293a4b5c6",
)

FIXTURE_MODELS: dict[str, BaseModel] = {
    "ReadyStep": ReadyStep(
        name="clone",
        status=StepStatus.in_progress,
        error="transient failure",
    ),
    "ReadyzReport": ReadyzReport(
        ready=True,
        phase="ready",
        steps=[
            ReadyStep(name="clone", status=StepStatus.in_progress, error="transient failure"),
        ],
    ),
    "TunnelStatus": TunnelStatus(
        state=TunnelState.login_required,
        url="vscode://vscode-remote/tunnel+kubecoder-a3efb1/work/DesignAssistant/DesignAssistant.code-workspace?windowId=_blank",
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
        expires_at=_DT,  # type: ignore[arg-type]
    ),
    # `awaiting-identity` is the hyphenated slug, carried here (not the plain `running`) so the
    # Go enum-identifier synthesis is proven on the wire; the minimal fixture carries `running`.
    "SshdStatus": SshdStatus(
        state=SshdState.awaiting_identity,
        opens="/work/DesignAssistant/DesignAssistant.code-workspace",
        certificate_not_after=_DT,  # type: ignore[arg-type]
    ),
    "SshdHostIdentity": SshdHostIdentity(
        private_key=_HOST_KEY_PEM,
        certificate="ssh-ed25519-cert-v01@openssh.com AAAAIHNzaC1lZDI1NTE5 host\n",
    ),
    # `inUse` MUST be True here: a False would be a Go zero leaf the `_assert_no_zero_values`
    # guard rejects. The required False stays on the wire in the minimal fixture.
    "EnvActivity": EnvActivity(in_use=True, last_used_at=_DT),  # type: ignore[arg-type]
    "EditorStatus": EditorStatus(
        state=EditorState.running,
        opens="/work/DesignAssistant/DesignAssistant.code-workspace",
        port=44558,
    ),
    "EditorToken": EditorToken(token="9f2c4e7a1b3d5f60718293a4b5c6d7e8"),
    "HeldCertificate": _HELD_CERTIFICATE,
    # `awaiting-certificate` is the hyphenated slug, here for the Go enum identifier as sshd's is;
    # the minimal fixture carries `serving`.
    "HttpsStatus": HttpsStatus(
        state=HttpsState.awaiting_certificate, certificate=_HELD_CERTIFICATE
    ),
    "HttpsCertificate": HttpsCertificate(private_key=_HTTPS_KEY, certificate_chain=_HTTPS_CHAIN),
    "WorkerStatus": WorkerStatus(
        env_id="ns-proj-abc123",
        phase="ready",
        code_tunnel=TunnelStatus(
            state=TunnelState.login_required,
            url="vscode://vscode-remote/tunnel+kubecoder-a3efb1/work/DesignAssistant/DesignAssistant.code-workspace?windowId=_blank",
            verification_uri="https://github.com/login/device",
            user_code="ABCD-1234",
            expires_at=_DT,  # type: ignore[arg-type]
        ),
        sshd=SshdStatus(
            state=SshdState.awaiting_identity,
            opens="/work/DesignAssistant/DesignAssistant.code-workspace",
            certificate_not_after=_DT,  # type: ignore[arg-type]
        ),
        editor=EditorStatus(
            state=EditorState.running,
            opens="/work/DesignAssistant/DesignAssistant.code-workspace",
            port=44558,
        ),
        https=HttpsStatus(state=HttpsState.awaiting_certificate, certificate=_HELD_CERTIFICATE),
        setup=SetupStatus(
            overall=SetupStepStatus.succeeded,
            steps=[
                SetupStep(
                    name="apt-install",
                    command="apt-get install -y openjdk-8-jdk",
                    status=SetupStepStatus.succeeded,
                    output_tail="Setting up openjdk-8-jdk ...",
                ),
            ],
        ),
        setup_final=True,
        # Non-empty: an `omitempty` list left empty drops silently on the Go remarshal, which is
        # the one break `root`'s gate cannot see.
        sessions=[
            SessionView(
                name="claude",
                title="Investigating the failing round-trip test",
                state=SessionState.running,
                mode=SessionMode.interactive,
                cwd="proj",
                last_activity_at=_DT,  # type: ignore[arg-type]
                working=True,
                session_id="sess-abc123",
            ),
        ],
        activity=EnvActivity(in_use=True, last_used_at=_DT),  # type: ignore[arg-type]
    ),
    "WorkerGithub": WorkerGithub(level=GithubLevel.rw),
    "WorkerCodeTunnel": WorkerCodeTunnel(auto_start=True, tunnel_name="ns-proj-abc123"),
    "WorkerSshd": WorkerSshd(
        port=44522,
        authorized_keys=["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 pieter@workstation"],
    ),
    "WorkerHttpsPort": WorkerHttpsPort(port=5000, pod_port=44560),
    "WorkerKubeconfig": WorkerKubeconfig(
        file="config", description="read-only on the dev and prd clusters"
    ),
    "WorkerPreamble": WorkerPreamble(instructions="repo is a monorepo; python 3.13"),
    "InstructionSection": InstructionSection(
        name="postgres",
        instructions="Postgres listens on :5432; connect with psql.",
    ),
    "Port": Port(name="web", port=5000, type=PortType.http, url="http://ns-proj-abc123.home:5000"),
    "ExposedPort": ExposedPort(
        port=9000, type=PortType.https, url="https://ns-proj-abc123.home:9000"
    ),
    "WorkerService": WorkerService(
        name="minio",
        exposed_ports=[
            ExposedPort(port=9000, type=PortType.https, url="https://ns-proj-abc123.home:9000"),
        ],
        memory_limit="2Gi",
    ),
    "WorkerEnvConfig": WorkerEnvConfig(
        env_id="ns-proj-abc123",
        cwd="proj",
        host="ns-proj-abc123.home",
        dns_name="ns-proj-abc123.home",
        memory_limit="9Gi",
        github=WorkerGithub(level=GithubLevel.rw),
        code_tunnel=WorkerCodeTunnel(auto_start=True, tunnel_name="ns-proj-abc123"),
        sshd=WorkerSshd(
            port=44522,
            authorized_keys=["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 pieter@workstation"],
        ),
        https_ports=[WorkerHttpsPort(port=5000, pod_port=44560)],
        preamble=WorkerPreamble(instructions="repo is a monorepo; python 3.13"),
        instruction_sections=[
            InstructionSection(
                name="postgres",
                instructions="Postgres listens on :5432; connect with psql.",
            ),
        ],
        packages=["openjdk-8-jdk", "jq"],
        setup=["uv sync", "pnpm install"],
        repo_dirs=["DesignAssistant", "shared-lib"],
        kubeconfigs=[
            WorkerKubeconfig(file="config", description="read-only on the dev and prd clusters"),
        ],
        ports=[
            Port(name="web", port=5000, type=PortType.http, url="http://ns-proj-abc123.home:5000"),
        ],
        services=[
            WorkerService(
                name="minio",
                exposed_ports=[
                    ExposedPort(
                        port=9000, type=PortType.https, url="https://ns-proj-abc123.home:9000"
                    ),
                ],
                memory_limit="2Gi",
            ),
        ],
        image_builder=True,
        fleet_admin=True,
        samba=True,
        sandbox_app_armor_profile="kubecoder-sandbox",
        control_port=44555,
    ),
    # NON-ZERO everywhere: a non-`running`, non-empty enum slug (`succeeded`/`failed`) on each
    # step and a non-empty `outputTail`. `skipped` / an empty `outputTail` would be a zero-ish
    # leaf that `_assert_no_zero_values` rejects and that breaks the Go byte-equal remarshal;
    # those cases live in the pytest tests (test_contracts.py), never here.
    "SetupStep": SetupStep(
        name="apt-install",
        command="apt-get install -y openjdk-8-jdk",
        status=SetupStepStatus.failed,
        output_tail="Unable to locate package openjdk-8-jdk",
    ),
    "SetupStatus": SetupStatus(
        overall=SetupStepStatus.succeeded,
        steps=[
            SetupStep(
                name="apt-install",
                command="apt-get install -y openjdk-8-jdk",
                status=SetupStepStatus.succeeded,
                output_tail="Setting up openjdk-8-jdk ...",
            ),
        ],
    ),
    "Problem": Problem(
        type=ProblemType.capability_unavailable.value,
        title="Capability unavailable",
        status=409,
        detail="the code-tunnel capability is not enabled for this env",
    ),
    "NudgeExclusion": NudgeExclusion(last_used_at=_DT),  # type: ignore[arg-type]
    # `was_working` (slice 133), `nudge_queued` (slice 200) and `was_working_shell` (slice 243)
    # MUST be True here: a False would be a Go zero leaf the `_assert_no_zero_values` guard
    # rejects. The absent shape is the minimal fixture; the False case lives in the pytest tests
    # (test_contracts.py). The slice-217 display fields and the slice-243 exclusion carry
    # non-zero values for the same reason.
    "SessionEntry": SessionEntry(
        name="claude",
        session_id="sess-abc123",
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        status=SessionRegistryStatus.was_running,
        was_working=True,
        nudge_queued=True,
        title="Investigating the failing round-trip test",
        transcript_mtime=_DT,  # type: ignore[arg-type]
        transcript_size=48123,
        was_working_shell=True,
        nudge_exclusion=NudgeExclusion(last_used_at=_DT),  # type: ignore[arg-type]
    ),
    "RuntimeState": RuntimeState(
        sessions=[
            SessionEntry(
                name="claude",
                session_id="sess-abc123",
                cwd="proj",
                last_activity_at=_DT,  # type: ignore[arg-type]
                status=SessionRegistryStatus.was_running,
                was_working=True,
                nudge_queued=True,
                title="Investigating the failing round-trip test",
                transcript_mtime=_DT,  # type: ignore[arg-type]
                transcript_size=48123,
                was_working_shell=True,
                nudge_exclusion=NudgeExclusion(last_used_at=_DT),  # type: ignore[arg-type]
            ),
        ],
    ),
    # The required `mode` discriminator (slice 075) and the required `title` (slice 126) are set
    # on every SessionView projection, and the headless-only `sessionId` (slice 215) carries a
    # non-zero value here regardless of `mode` — the full set proves tag fidelity, not kind
    # semantics (the same reason StatusSnapshot's full fixture sets the interactive `attached`).
    "SessionView": SessionView(
        name="claude",
        title="Investigating the failing round-trip test",
        state=SessionState.running,
        mode=SessionMode.interactive,
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        working=True,
        session_id="sess-abc123",
    ),
    "SessionListResponse": SessionListResponse(
        sessions=[
            SessionView(
                name="claude",
                title="Investigating the failing round-trip test",
                state=SessionState.running,
                mode=SessionMode.interactive,
                cwd="proj",
                last_activity_at=_DT,  # type: ignore[arg-type]
                working=True,
                session_id="sess-abc123",
            ),
        ],
    ),
    "SessionOpResult": SessionOpResult(
        name="claude-2",
        state=SessionState.running,
        session_id="sess-new",
    ),
    # Every field MUST be a non-empty string: a None would serialize to a Go zero leaf the
    # `_assert_no_zero_values` guard rejects (and `*string,omitempty` would drop on remarshal).
    # The absent ⇒ None cases live only in the pytest tests (test_contracts.py), never here.
    "SessionStartRequest": SessionStartRequest(
        cwd="DesignAssistant/docs",
        initial_prompt="run the test suite and report what fails",
    ),
    # A non-empty list of non-empty plain-ASCII /work-relative dir names (no `<`/`>`/`&`): an
    # empty list would be a zero leaf the guard rejects and break the Go byte-equal remarshal.
    # `configured_cwd` is required, so its value rides both fixture sets.
    "SessionCwdsResponse": SessionCwdsResponse(
        cwds=["DesignAssistant", "DesignAssistant/docs"],
        configured_cwd="DesignAssistant",
    ),
    # EVERY field non-zero (slice 075): the required name/title/mode/cwd/lastActivityAt plus each
    # kind-specific optional set to a non-empty, non-`<`/`>`/`&` value so no `*T,omitempty` field
    # drops on the Go remarshal. `mode`/`status` carry non-trivial enum slugs; the absent-optional
    # (nil) shape lives in the minimal fixture + the pytest tests, never here.
    "StatusSnapshot": StatusSnapshot(
        name="claude",
        title="Investigating the failing round-trip test",
        mode=SessionMode.headless,
        cwd="/work/DesignAssistant",
        last_activity_at=_DT,  # type: ignore[arg-type]
        attached=True,
        status=HeadlessStatus.busy,
        turn=3,
        session_id="sess-abc123",
        agent="claude",
        model="sonnet",
    ),
    # All-optional input body (slice 075): every field non-zero so no `omitempty` field drops on
    # the Go remarshal — including a non-empty `env` list of plain NAME=VALUE tokens (slice 079;
    # order-preserving, values may legitimately contain `,`/`=`, none containing `<`/`>`/`&`), the
    # two `bool,omitempty` flags true, and a non-empty `mcpConfig` list carrying both legal value
    # shapes, a path and inline JSON (slice 179), plus the inverted-polarity cross-session opt-in
    # true (slice 194), and the four slice-249 knobs set: the three booleans true and two absolute
    # writable dirs. The empty-body ({}) case lives in the minimal fixture + pytest tests.
    "HeadlessCreateRequest": HeadlessCreateRequest(
        cwd="DesignAssistant/docs",
        resume="sess-prev99",
        agent="claude",
        model="sonnet",
        reasoning_effort="high",
        env=["TZ=UTC", "GREETING=hello,world", "EXPR=a=b"],
        disable_slash_commands=True,
        strict_mcp_config=True,
        mcp_config=[".mcp.json", '{"mcpServers":{"probe":{"command":"probe"}}}'],
        enable_cross_session_messaging=True,
        sandbox=True,
        sandbox_writable_dirs=["/work/DesignAssistant/out", "/work/scratch"],
        sandbox_read_only_cwd=True,
        disable_fleet_admin=True,
    ),
    # The required `message` (slice 075): plain ASCII, no `<`/`>`/`&`; `midTurn` true, its
    # non-default value.
    "HeadlessSendRequest": HeadlessSendRequest(message="run the test suite", mid_turn=True),
    # Both required fields non-zero (slice 075): a plain-ASCII condensed line + a non-zero offset.
    "LogEvent": LogEvent(line="assistant produced output", offset=1024),
    # Every field required and non-zero (slice 245): a plain-ASCII message, `final` true, a
    # non-zero turn and offset.
    "MessageEvent": MessageEvent(text="All tests passed.", final=True, turn=3, offset=2048),
    # EVERY field non-zero (slice 075): the required `turn` plus each optional (result/isError/
    # interrupted) set — a non-empty result string and true flags — so no `*T,omitempty` drops.
    "ResultEvent": ResultEvent(
        turn=3,
        result="all tests passed",
        is_error=True,
        interrupted=True,
    ),
    # A non-empty list of non-empty plain-ASCII condensed lines (no `<`/`>`/`&`): an empty list
    # is a zero leaf the guard rejects; the empty-body ({}) case lives in the minimal fixture.
    "SessionLogResponse": SessionLogResponse(
        lines=["assistant produced output", "tool bash exited zero"],
    ),
    # The optional `message` MUST be non-zero: it maps to a Go `*string,omitempty`, so a nil
    # (None) would be dropped on the remarshal and break byte-equality (the drift gate). The
    # string is ALSO plain ASCII with no `<`/`>`/`&`: Python's json.dumps does not escape
    # those chars but Go's encoding/json.Marshal HTML-escapes them, so an HTML-bearing value
    # (even though non-zero) would re-marshal to different bytes and red the gate.
    "AgentNotificationForward": AgentNotificationForward(
        env_id="ns-proj-abc123",
        kind=NotificationKind.notification,
        message="build finished",
    ),
    # The optional `project` selector present + non-empty so the Go `*string,omitempty` never
    # drops on the remarshal; the absent-selector (all-components) shape is the minimal fixture.
    "ProjectCommandRequest": ProjectCommandRequest(project="backend"),
    # NON-ZERO everywhere forces the (semantically impossible) ok=true + nonzero-exitCode +
    # nothingRan=true combination: `_assert_no_zero_values` requires a True bool and a nonzero int,
    # yet ok=(exitCode==0). The realistic pairings (success true/0, failure false/nonzero) live in
    # the minimal fixture + the pytest tests, never here.
    "ProjectCommandResult": ProjectCommandResult(
        ok=True,
        exit_code=42,
        output="backend build ran",
        nothing_ran=True,
    ),
}

# Required-fields-only (minimal / absent-optional) instances mirroring FIXTURE_MODELS
# key-for-key. Each carries ONLY its required fields; every optional / defaulted field is left
# at its default so `exclude_none=True, exclude_defaults=True` OMITS it (never present-null,
# never an empty-default list) — the shape that matches the Go pointer/omitempty + empty-slice
# drop and round-trips byte-stable (the worker's WK-01 Go remarshal). A model whose fields are
# all required yields a minimal fixture identical to a required-only build (uniform coverage).
MINIMAL_FIXTURE_MODELS: dict[str, BaseModel] = {
    "ReadyStep": ReadyStep(name="clone", status=StepStatus.in_progress),
    "ReadyzReport": ReadyzReport(ready=True, phase="ready"),
    # The inactive-tunnel runtime-common shape: only the required `state`, no url/userCode/etc.
    "TunnelStatus": TunnelStatus(state=TunnelState.inactive),
    # Required-only: the plain `running` slug, opens / certificateNotAfter absent (omitted).
    "SshdStatus": SshdStatus(state=SshdState.running),
    # Required-only: the key with no certificate — the CA-unreachable push.
    "SshdHostIdentity": SshdHostIdentity(
        private_key=_HOST_KEY_PEM,
    ),
    # Required-only: `inUse` is required, so its `false` stays on the wire.
    "EnvActivity": EnvActivity(in_use=False),
    # Required-only: the `starting` slug, `opens` and `port` absent (omitted).
    "EditorStatus": EditorStatus(state=EditorState.starting),
    "EditorToken": EditorToken(token="9f2c4e7a1b3d5f60718293a4b5c6d7e8"),
    # Every field required (no defaults) → the minimal build equals the required-only build.
    "HeldCertificate": _HELD_CERTIFICATE,
    # Required-only: the plain `serving` slug, `certificate` absent (omitted).
    "HttpsStatus": HttpsStatus(state=HttpsState.serving),
    # Both fields required (no defaults) → the minimal build equals the required-only build.
    "HttpsCertificate": HttpsCertificate(private_key=_HTTPS_KEY, certificate_chain=_HTTPS_CHAIN),
    "WorkerStatus": WorkerStatus(
        env_id="ns-proj-abc123",
        phase="ready",
        code_tunnel=TunnelStatus(state=TunnelState.inactive),
        sshd=SshdStatus(state=SshdState.running),
        editor=EditorStatus(state=EditorState.starting),
        https=HttpsStatus(state=HttpsState.disabled),
        setup_final=False,
        activity=EnvActivity(in_use=False),
    ),
    "WorkerGithub": WorkerGithub(level=GithubLevel.rw),
    "WorkerCodeTunnel": WorkerCodeTunnel(tunnel_name="ns-proj-abc123"),
    # Every field required (no defaults) → the minimal build equals the required-only build.
    "WorkerSshd": WorkerSshd(
        port=44522,
        authorized_keys=["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 pieter@workstation"],
    ),
    # Both fields required (no defaults) → the minimal build equals the required-only build.
    "WorkerHttpsPort": WorkerHttpsPort(port=5000, pod_port=44560),
    # Both fields required (no defaults) → the minimal build equals the required-only build.
    "WorkerKubeconfig": WorkerKubeconfig(
        file="config", description="read-only on the dev and prd clusters"
    ),
    "WorkerPreamble": WorkerPreamble(),
    # Both fields required (no defaults) → the minimal build equals the required-only build.
    "InstructionSection": InstructionSection(
        name="postgres",
        instructions="Postgres listens on :5432; connect with psql.",
    ),
    # The L4 slugs, whose URL is legitimately absent (only http/https are URL-addressable): the
    # minimal pair is where the `tcp/udp` slug — the one PortType value carrying a separator — is
    # exercised on the Go remarshal.
    "Port": Port(name="raw", port=6000, type=PortType.tcp),
    "ExposedPort": ExposedPort(port=5432, type=PortType.tcp_udp),
    "WorkerService": WorkerService(name="postgres", memory_limit="1Gi"),
    "WorkerEnvConfig": WorkerEnvConfig(
        env_id="ns-proj-abc123",
        cwd="proj",
        host="ns-proj-abc123.home",
        dns_name="ns-proj-abc123.home",
        memory_limit="9Gi",
        github=WorkerGithub(level=GithubLevel.rw),
    ),
    "SetupStep": SetupStep(
        name="apt-install",
        command="apt-get install -y openjdk-8-jdk",
        status=SetupStepStatus.succeeded,
    ),
    "SetupStatus": SetupStatus(overall=SetupStepStatus.succeeded),
    "Problem": Problem(
        type=ProblemType.capability_unavailable.value,
        title="Capability unavailable",
        status=409,
    ),
    # All-optional → minimal is the empty object {}: an exclusion whose prior use is unknown.
    "NudgeExclusion": NudgeExclusion(),
    # Required-only (every optional — the evidence flags, the display fields and the exclusion —
    # absent ⇒ omitted).
    "SessionEntry": SessionEntry(
        name="claude",
        session_id="sess-abc123",
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        status=SessionRegistryStatus.was_running,
    ),
    "RuntimeState": RuntimeState(),
    # Required-only (the headless-only `session_id` absent ⇒ omitted). `working` is required, so
    # its `false` stays on the wire — the Go remarshal must not drop it.
    "SessionView": SessionView(
        name="claude",
        title="Investigating the failing round-trip test",
        state=SessionState.running,
        mode=SessionMode.interactive,
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        working=False,
    ),
    "SessionListResponse": SessionListResponse(),
    "SessionOpResult": SessionOpResult(
        name="claude-2",
        state=SessionState.running,
        session_id="sess-new",
    ),
    "SessionStartRequest": SessionStartRequest(),
    "SessionCwdsResponse": SessionCwdsResponse(configured_cwd="DesignAssistant"),
    # Required-only (slice 075 + the slice-126 `title`): name/title/mode/cwd/lastActivityAt; every
    # kind-specific optional is absent (nil) so it is OMITTED, matching the Go pointer/omitempty
    # drop.
    "StatusSnapshot": StatusSnapshot(
        name="claude",
        title="Investigating the failing round-trip test",
        mode=SessionMode.interactive,
        cwd="/work/DesignAssistant",
        last_activity_at=_DT,  # type: ignore[arg-type]
    ),
    # All-optional input body → minimal is the empty object {} (slice 075).
    "HeadlessCreateRequest": HeadlessCreateRequest(),
    # The single required `message` (slice 075).
    "HeadlessSendRequest": HeadlessSendRequest(message="run the test suite"),
    # Both fields required (slice 075) → the minimal build equals the required-only build.
    "LogEvent": LogEvent(line="assistant produced output", offset=1024),
    # Every field required (slice 245) → the minimal build carries them all; `final` false, the
    # value a minimal fixture is free to hold.
    "MessageEvent": MessageEvent(text="Running the suite now.", final=False, turn=3, offset=2048),
    # Required-only (slice 075): `turn`; result/isError/interrupted absent (nil) → omitted.
    "ResultEvent": ResultEvent(turn=3),
    # `lines` defaults to [] → the minimal build omits it, yielding the empty object {} (slice 075).
    "SessionLogResponse": SessionLogResponse(),
    # The payload-less status-changed poke: env_id + kind only (message absent).
    "AgentNotificationForward": AgentNotificationForward(
        env_id="ns-proj-abc123",
        kind=NotificationKind.status_changed,
    ),
    # All-optional input body → the optional `project` absent (= all components) → the empty {}.
    "ProjectCommandRequest": ProjectCommandRequest(),
    # All fields required → the minimal build equals the required-only build; the realistic
    # SUCCESS pairing (ok=true ⟺ exitCode=0, nothingRan=false), legitimately Go-zero on exitCode
    # and nothingRan (the minimal set is exempt from the no-zero-values guard).
    "ProjectCommandResult": ProjectCommandResult(
        ok=True,
        exit_code=0,
        output="backend build passed",
        nothing_ran=False,
    ),
}


def build_schema() -> dict[str, object]:
    """Build the normalized JSON Schema (the D067 projection) in memory.

    Pure: reads the live ``kubecoder_contracts`` models, applies the two normalization
    passes, and returns the schema dict. Does not touch the filesystem.
    """
    _, schema = models_json_schema(
        [(model, "serialization") for model in ROOT_MODELS],
        by_alias=True,
    )
    defs: dict[str, object] = schema["$defs"]

    # Merge ProblemType — unreachable transitively (Problem.type is `str`). Keep only the
    # stable `type` + `enum`; drop the volatile title/description so a docstring edit on
    # the enum does not churn the committed schema diff.
    problem_type = TypeAdapter(ProblemType).json_schema()
    defs["ProblemType"] = {"enum": problem_type["enum"], "type": problem_type["type"]}

    defs = collapse_nullables(defs)
    close_problem(defs)

    return {"$defs": defs, "$ref": SCHEMA_ROOT_REF}


def build_fixtures() -> dict[str, bytes]:
    """Build the golden wire fixtures (one per worker contract model) in memory.

    Pure: serializes each fully-populated instance ``by_alias`` in JSON mode, sorted-key
    and compact (go-jsonschema marshals struct fields alphabetically, so byte-equality with
    the Go remarshal requires sorted keys + compact separators), with a trailing newline.
    """
    fixtures: dict[str, bytes] = {}
    for wire_name, instance in FIXTURE_MODELS.items():
        payload = instance.model_dump(by_alias=True, mode="json")
        text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        fixtures[wire_name] = text.encode("utf-8")
    return fixtures


def build_minimal_fixtures() -> dict[str, bytes]:
    """Build the minimal / absent-optional wire fixtures (one per worker contract model).

    Pure: mirrors ``build_fixtures`` but serializes each required-fields-only instance with
    ``exclude_none=True, exclude_defaults=True`` so every absent optional and empty-default
    list is OMITTED (not present-null) — the shape a Go pointer/omitempty + empty-slice drop
    round-trips byte-stable (the worker's WK-01 remarshal). Same sorted-key + compact +
    trailing-newline discipline as the full fixtures.
    """
    fixtures: dict[str, bytes] = {}
    for wire_name, instance in MINIMAL_FIXTURE_MODELS.items():
        payload = instance.model_dump(
            by_alias=True, mode="json", exclude_none=True, exclude_defaults=True
        )
        text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        fixtures[wire_name] = text.encode("utf-8")
    return fixtures


def build_tool_defs() -> bytes:
    """Build the MCP tool-definitions JSON artifact (the Go-embeddable ``tooldefs.json``).

    Pure: serializes ``tool_definitions()`` ``by_alias`` in JSON mode, sorted-key and with
    stable separators + a trailing newline, so re-emission is byte-identical (the gate's
    invariant) — the same discipline as the schema/fixture writers. The worker embeds these
    bytes verbatim; the per-tool argument schema is derived from the pydantic arg model with
    every ``title`` (the pydantic auto-titles, root and per-property) stripped (see
    ``mcp.py``).
    """
    payload = [
        definition.model_dump(by_alias=True, mode="json") for definition in tool_definitions()
    ]
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    return text.encode("utf-8")


def build_tool_defs_embed_go() -> bytes:
    """Build the generated Go embed shim that exports the canonical ``tooldefs.json`` bytes.

    Pure: returns a fixed, already-gofmt-clean ``.go`` source that ``//go:embed``s the
    same-package ``tooldefs.json`` and exposes it as the exported ``ToolDefsJSON`` ``[]byte``.
    ``go:embed`` cannot reach across a package directory, so this shim lives beside the
    canonical artifact and re-exports its exact bytes for import elsewhere in the worker
    module (#46). The content is a constant, so re-emission is byte-identical (the gate's
    invariant); it must be gofmt-clean exactly as written — the drift gate's
    ``gofmt -l internal/contracts`` reds on any deviation.
    """
    return (
        b"// Code generated by tools/contracts_codegen, DO NOT EDIT.\n"
        b"\n"
        b"package contracts\n"
        b"\n"
        b'import _ "embed"\n'
        b"\n"
        b"// ToolDefsJSON is the canonical MCP tool-definitions artifact, embedded from the\n"
        b"// same-package tooldefs.json so other packages in the worker module can import the\n"
        b"// exact canonical bytes (the codegen emits both this shim and tooldefs.json in one\n"
        b"// pass).\n"
        b"//\n"
        b"//go:embed tooldefs.json\n"
        b"var ToolDefsJSON []byte\n"
    )


def build_reserved_ports_go() -> bytes:
    """Build the generated Go source that carries ``RESERVED_PORTS``, the range of port numbers the
    manifest model refuses, and ``HTTPS_PORTS``, the part of it that the controller hands out, each
    as two constants.

    Pure, and gofmt-clean exactly as written, as the drift gate's ``gofmt -l`` needs it. The ranges
    are a rule's and no model's field, so the schema cannot carry them.
    """
    return (
        "// Code generated by tools/contracts_codegen, DO NOT EDIT.\n"
        "\n"
        "package contracts\n"
        "\n"
        "// ReservedPortFirst and ReservedPortLast bound the port numbers KubeCoder keeps for its\n"
        "// own listeners in an environment's pod. The manifest model refuses a repository that\n"
        "// declares one of them.\n"
        "const (\n"
        f"\tReservedPortFirst = {RESERVED_PORTS[0]}\n"
        f"\tReservedPortLast  = {RESERVED_PORTS[-1]}\n"
        ")\n"
        "\n"
        "// HttpsPortFirst and HttpsPortLast bound the ones that the controller hands out, one to\n"
        "// each port whose HTTPS the worker ends. No other listener of KubeCoder's takes one.\n"
        "const (\n"
        f"\tHttpsPortFirst = {HTTPS_PORTS[0]}\n"
        f"\tHttpsPortLast  = {HTTPS_PORTS[-1]}\n"
        ")\n"
    ).encode()


def write_artifacts(output_dir: Path) -> None:
    """Write the normalized schema + golden fixtures + tool-defs artifact into ``output_dir``.

    The schema lands at ``<output_dir>/contracts.schema.json``, the fully-populated fixtures
    at ``<output_dir>/testdata/<wireName>.json``, the minimal / absent-optional fixtures at
    ``<output_dir>/testdata/minimal/<wireName>.json``, the MCP tool definitions at
    ``<output_dir>/tooldefs.json``, the generated Go embed shim that re-exports those
    bytes at ``<output_dir>/tooldefs_gen.go``, and the reserved port ranges at
    ``<output_dir>/reservedports_gen.go``. Each is serialized with sorted keys + a
    trailing newline so re-emission is byte-identical (the gate's invariant).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    schema_text = json.dumps(build_schema(), indent=2, sort_keys=True) + "\n"
    (output_dir / "contracts.schema.json").write_text(schema_text, encoding="utf-8")

    (output_dir / "tooldefs.json").write_bytes(build_tool_defs())
    (output_dir / "tooldefs_gen.go").write_bytes(build_tool_defs_embed_go())
    (output_dir / "reservedports_gen.go").write_bytes(build_reserved_ports_go())

    testdata_dir = output_dir / "testdata"
    testdata_dir.mkdir(parents=True, exist_ok=True)
    for wire_name, payload in build_fixtures().items():
        (testdata_dir / f"{wire_name}.json").write_bytes(payload)

    # The minimal / absent-optional golden fixtures land in a `minimal/` subdir. The existing
    # Go round-trip skips non-`.json` dir entries, so this subdir does not perturb the current
    # pass until the worker (WK-01) wires the second, minimal-projection round-trip.
    minimal_dir = testdata_dir / "minimal"
    minimal_dir.mkdir(parents=True, exist_ok=True)
    for wire_name, payload in build_minimal_fixtures().items():
        (minimal_dir / f"{wire_name}.json").write_bytes(payload)


def build_typescript_declarations() -> bytes:
    """Build the committed TypeScript declarations (the slice-186 projection) in memory.

    Pure: reads the live ``kubecoder_contracts`` models through the SAME serialization view the
    Go projection is built from, then renders the def closure of ``TS_ROOT_MODELS`` directly to
    ``.d.ts`` text. NEITHER ``normalize.py`` pass runs — both are Go fidelity fixes and both are
    lossy here (``collapse_nullables`` would drop the null branch TypeScript renders natively,
    ``close_problem`` would close a model that is ``extra="allow"``). There is no intermediate
    schema to commit and no third-party generator, so this is the whole recipe.
    """
    _, schema = models_json_schema(
        [(model, "serialization") for model in TS_ROOT_MODELS],
        by_alias=True,
    )
    return render_declarations(schema["$defs"]).encode("utf-8")


def write_typescript_artifacts(output_dir: Path) -> None:
    """Write the TypeScript declarations into ``output_dir`` as ``contracts.d.ts``.

    Emits text only — no ``node_modules``, no compiler. Proving the artifact is valid TypeScript
    is a separate ``tsc`` step in the same gate.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "contracts.d.ts").write_bytes(build_typescript_declarations())


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def default_output_dir() -> Path:
    """The committed Go contracts package dir, resolved relative to this file."""
    return _repo_root() / "worker" / "internal" / "contracts"


def default_typescript_output_dirs() -> tuple[Path, ...]:
    """The committed TypeScript declarations dirs — one per consumer, relative to this file.

    Both extensions read the SAME projection, so each directory receives the same bytes: a shape
    either one needs is a root of `TS_ROOT_MODELS`, never a per-consumer artifact. Each sits
    outside its extension's sources on purpose, so the layout its TypeScript conversion lands is
    free to change without moving the artifact."""
    return (
        _repo_root() / "vscode-extension" / "contracts",
        _repo_root() / "vscode-desktop" / "contracts",
    )


def main() -> int:
    write_artifacts(default_output_dir())
    for typescript_output_dir in default_typescript_output_dirs():
        write_typescript_artifacts(typescript_output_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
