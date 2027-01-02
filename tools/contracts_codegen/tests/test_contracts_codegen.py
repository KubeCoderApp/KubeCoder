"""Tests for the worker contracts → Go codegen emitter (slice 001, D067).

Drives the in-memory builders (`build_schema` / `build_fixtures` / `build_tool_defs`) and
the `tmp_path` writer seam — no real repo path, no subprocess, no network. Reads
`kubecoder_contracts` live. Verifies the normalized projection (50 defs incl. ProblemType,
Problem closed, nullables collapsed, enum/alias slugs verbatim), determinism/idempotence,
the fully-populated fixtures, the union-escape guard, and the MCP tool-defs artifact.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from kubecoder_contracts import HTTPS_PORTS, RESERVED_PORTS
from tools.contracts_codegen.__main__ import (
    FIXTURE_MODELS,
    MINIMAL_FIXTURE_MODELS,
    build_fixtures,
    build_minimal_fixtures,
    build_schema,
    build_tool_defs,
    write_artifacts,
)
from tools.contracts_codegen.normalize import collapse_nullables

EXPECTED_DEFS = {
    "AgentNotificationForward",
    "EditorState",
    "EditorStatus",
    "EditorToken",
    "EnvActivity",
    "ExposedPort",
    "GithubLevel",
    "HeadlessCreateRequest",
    "HeadlessSendRequest",
    "HeadlessStatus",
    "HeldCertificate",
    "HttpsCertificate",
    "HttpsState",
    "HttpsStatus",
    "InstructionSection",
    "LogEvent",
    "MessageEvent",
    "NotificationKind",
    "NudgeExclusion",
    "Port",
    "PortType",
    "Problem",
    "ProblemType",
    "ProjectCommandRequest",
    "ProjectCommandResult",
    "ReadyStep",
    "ReadyzReport",
    "ResultEvent",
    "RuntimeState",
    "SessionCwdsResponse",
    "SessionEntry",
    "SessionListResponse",
    "SessionLogResponse",
    "SessionMode",
    "SessionOpResult",
    "SessionRegistryStatus",
    "SessionStartRequest",
    "SessionState",
    "SessionView",
    "SetupStatus",
    "SetupStep",
    "SetupStepStatus",
    "SshdHostIdentity",
    "SshdState",
    "SshdStatus",
    "StatusSnapshot",
    "StepStatus",
    "TunnelState",
    "TunnelStatus",
    "WorkerCodeTunnel",
    "WorkerEnvConfig",
    "WorkerGithub",
    "WorkerHttpsPort",
    "WorkerKubeconfig",
    "WorkerPreamble",
    "WorkerService",
    "WorkerSshd",
    "WorkerStatus",
}

PROBLEM_TYPE_SLUGS = [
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


def _has_null_anyof(node: Any) -> bool:
    """True if any node in the tree carries an anyOf with a {"type": "null"} branch."""
    if isinstance(node, dict):
        if "anyOf" in node and any(
            isinstance(b, dict) and b.get("type") == "null" for b in node["anyOf"]
        ):
            return True
        return any(_has_null_anyof(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_null_anyof(item) for item in node)
    return False


def test_schema_has_58_defs_including_problem_type() -> None:
    # TS-04-01: exactly 58 defs, exact key set incl. ProblemType (unreachable transitively),
    # the AgentNotificationForward + NotificationKind defs (slice 004), the
    # SetupStatus/SetupStep/SetupStepStatus closure reachable from WorkerStatus.setup (slice 005),
    # the SessionCwdsResponse + SessionStartRequest worker-closure shapes (slice 049), the
    # slice-075 headless drive shapes (StatusSnapshot / HeadlessCreateRequest /
    # HeadlessSendRequest / LogEvent / ResultEvent / SessionLogResponse + the SessionMode /
    # HeadlessStatus enums), the slice-077 InstructionSection reachable from
    # WorkerEnvConfig.instructionSections, and the slice-076 remote project-command shapes
    # (ProjectCommandRequest / ProjectCommandResult), and the slice-243 EnvActivity reachable from
    # WorkerStatus.activity and NudgeExclusion reachable from SessionEntry.nudgeExclusion, and the
    # slice-245 MessageEvent stream payload, the EditorStatus / EditorState reachable
    # from WorkerStatus.editor, the EditorToken the editor's token route answers, the
    # HttpsStatus / HttpsState / HeldCertificate reachable from WorkerStatus.https, the
    # HttpsCertificate pushed to the worker, and the WorkerHttpsPort reachable from
    # WorkerEnvConfig.httpsPorts.
    defs = build_schema()["$defs"]
    assert set(defs) == EXPECTED_DEFS
    assert len(defs) == 58


def test_problem_type_present_with_all_slugs() -> None:
    # TS-01-02: ProblemType carries all kebab slugs verbatim, in order.
    defs = build_schema()["$defs"]
    assert defs["ProblemType"]["enum"] == PROBLEM_TYPE_SLUGS


def test_problem_is_closed_with_exact_key_set() -> None:
    # TS-01-03: Problem closed; property key set is exactly {type,title,status,detail}.
    problem = build_schema()["$defs"]["Problem"]
    assert problem["additionalProperties"] is False
    assert set(problem["properties"]) == {"type", "title", "status", "detail"}


def test_no_surviving_nullable_anyof_anywhere() -> None:
    # TS-01-04: nullables collapsed — no anyOf:[...,null] survives anywhere in the schema.
    defs = build_schema()["$defs"]
    assert not _has_null_anyof(defs)


def test_specific_nullables_collapse_to_non_null_branch() -> None:
    # TS-01-04 (cont.): the datetime, scalar, and $ref nullable cases collapse correctly.
    defs = build_schema()["$defs"]
    expires_at = defs["TunnelStatus"]["properties"]["expiresAt"]
    assert expires_at == {"format": "date-time", "title": "Expiresat", "type": "string"}
    detail = defs["Problem"]["properties"]["detail"]
    assert detail["type"] == "string" and "anyOf" not in detail
    code_tunnel = defs["WorkerEnvConfig"]["properties"]["codeTunnel"]
    assert code_tunnel == {"$ref": "#/$defs/WorkerCodeTunnel"}
    sshd = defs["WorkerEnvConfig"]["properties"]["sshd"]
    assert sshd == {"$ref": "#/$defs/WorkerSshd"}


def test_enum_wire_values_verbatim() -> None:
    # TS-01-05: non-trivial enum slugs survive verbatim.
    defs = build_schema()["$defs"]
    assert "in-progress" in defs["StepStatus"]["enum"]
    assert "login_required" in defs["TunnelState"]["enum"]
    assert "awaiting-identity" in defs["SshdState"]["enum"]
    assert "awaiting-certificate" in defs["HttpsState"]["enum"]
    assert defs["GithubLevel"]["enum"] == ["none", "rw"]


def test_setup_step_status_enum_verbatim() -> None:
    # TS-04-02: SetupStepStatus carries the verbatim advisory slugs, distinct from StepStatus.
    defs = build_schema()["$defs"]
    assert defs["SetupStepStatus"]["enum"] == ["running", "succeeded", "failed", "skipped"]


def test_setup_step_output_tail_alias() -> None:
    # TS-04-03: the camelCase `outputTail` alias survives alongside name/command/status.
    defs = build_schema()["$defs"]
    assert set(defs["SetupStep"]["properties"]) == {"name", "command", "status", "outputTail"}


def test_aliases_verbatim() -> None:
    # TS-01-06: explicit camelCase aliases are literal property keys.
    defs = build_schema()["$defs"]
    assert "autoStart" in defs["WorkerCodeTunnel"]["properties"]
    assert "controlPort" in defs["WorkerEnvConfig"]["properties"]
    assert "codeTunnel" in defs["WorkerEnvConfig"]["properties"]
    assert "authorizedKeys" in defs["WorkerSshd"]["properties"]
    assert "certificateNotAfter" in defs["SshdStatus"]["properties"]
    assert "privateKey" in defs["SshdHostIdentity"]["properties"]
    assert "tunnelName" in defs["WorkerCodeTunnel"]["properties"]
    for key in ("verificationUri", "userCode", "expiresAt"):
        assert key in defs["TunnelStatus"]["properties"]


def test_emission_is_deterministic_and_idempotent(tmp_path: Path) -> None:
    # TS-01-07 / TS-05-05: re-emitting into a fresh dir yields byte-identical schema + full
    # fixtures AND byte-identical minimal fixtures. The top-level testdata/ compare iterates
    # FILES only (`if p.is_file()`) so the new testdata/minimal/ subdir does not raise
    # IsADirectoryError; a second compare walks testdata/minimal/ to prove the minimal
    # projection is itself deterministic/idempotent (not merely skipped).
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    write_artifacts(dir_a)
    write_artifacts(dir_b)

    assert (dir_a / "contracts.schema.json").read_bytes() == (
        dir_b / "contracts.schema.json"
    ).read_bytes()

    files_a = sorted(p.name for p in (dir_a / "testdata").iterdir() if p.is_file())
    files_b = sorted(p.name for p in (dir_b / "testdata").iterdir() if p.is_file())
    assert files_a == files_b
    for name in files_a:
        assert (dir_a / "testdata" / name).read_bytes() == (dir_b / "testdata" / name).read_bytes()

    minimal_a = sorted(p.name for p in (dir_a / "testdata" / "minimal").iterdir() if p.is_file())
    minimal_b = sorted(p.name for p in (dir_b / "testdata" / "minimal").iterdir() if p.is_file())
    assert minimal_a == minimal_b
    for name in minimal_a:
        assert (dir_a / "testdata" / "minimal" / name).read_bytes() == (
            dir_b / "testdata" / "minimal" / name
        ).read_bytes()


def test_union_escape_raises() -> None:
    # TS-01-08: an anyOf with two non-null branches (untagged union) raises, not silently
    # left for the generator to turn into interface{}.
    node = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    with pytest.raises(ValueError, match="non-null branches"):
        collapse_nullables(node)


def test_all_null_anyof_raises() -> None:
    # TS-01-08 (cont.): a degenerate all-null anyOf (zero non-null branches) raises too —
    # the collapse is total on arity, failing loud on anything but exactly one non-null.
    node = {"anyOf": [{"type": "null"}]}
    with pytest.raises(ValueError, match="non-null branches"):
        collapse_nullables(node)


def test_single_branch_anyof_collapses_to_non_null_branch() -> None:
    # TS-01-08 (cont.): a degenerate single-branch anyOf:[X] with no null tail collapses to
    # bare X (no surviving anyOf), identically to the anyOf:[X,null] nullable idiom.
    node = {"anyOf": [{"type": "string"}], "title": "Foo"}
    assert collapse_nullables(node) == {"type": "string", "title": "Foo"}
    ref_node = {"anyOf": [{"$ref": "#/$defs/WorkerCodeTunnel"}]}
    assert collapse_nullables(ref_node) == {"$ref": "#/$defs/WorkerCodeTunnel"}


def test_fixtures_fully_populated_sorted_compact_and_enum_bearing() -> None:
    # TS-01-09: every fixture is non-zero everywhere, sorted-key + compact, and the
    # enum-bearing fixtures carry in-progress / login_required / a ProblemType kebab slug /
    # a github slug.
    fixtures = build_fixtures()

    for wire_name, raw in fixtures.items():
        assert raw.endswith(b"\n"), wire_name
        body = raw.rstrip(b"\n")
        # Compact separators: no ", " or ": " spacing anywhere.
        assert b", " not in body and b": " not in body, wire_name
        parsed = json.loads(body)
        # Sorted-key + compact re-dump must reproduce the fixture body exactly.
        assert json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode() == body
        _assert_no_zero_values(parsed, wire_name)

    ready = json.loads(fixtures["ReadyzReport"])
    assert ready["steps"][0]["status"] == "in-progress"
    tunnel = json.loads(fixtures["TunnelStatus"])
    assert tunnel["state"] == "login_required"
    problem = json.loads(fixtures["Problem"])
    assert problem["type"] in PROBLEM_TYPE_SLUGS
    github = json.loads(fixtures["WorkerGithub"])
    assert github["level"] in {"none", "rw"}


def _assert_no_zero_values(node: Any, ctx: str) -> None:
    """Assert no leaf in the fixture is a Go zero value (false/0/""/[]) that omitempty would
    drop on the Go remarshal — that is what would break byte-equality."""
    if isinstance(node, dict):
        assert node, f"empty object in {ctx}"
        for value in node.values():
            _assert_no_zero_values(value, ctx)
    elif isinstance(node, list):
        assert node, f"empty list in {ctx}"
        for item in node:
            _assert_no_zero_values(item, ctx)
    elif isinstance(node, bool):
        assert node is True, f"falsey bool in {ctx}"
    elif isinstance(node, int):
        assert node != 0, f"zero int in {ctx}"
    elif isinstance(node, str):
        assert node != "", f"empty string in {ctx}"


def _assert_no_html_chars(node: Any, ctx: str) -> None:
    """Assert no fixture string leaf contains '<', '>', or '&'. Python's json.dumps (emit)
    does not escape those chars but Go's encoding/json.Marshal (remarshal) HTML-escapes them
    (<, >, &), so any such char would diverge the bytes and red the
    drift gate. This catches the next HTML-ish fixture value at pytest, not in CI."""
    if isinstance(node, dict):
        for value in node.values():
            _assert_no_html_chars(value, ctx)
    elif isinstance(node, list):
        for item in node:
            _assert_no_html_chars(item, ctx)
    elif isinstance(node, str):
        for char in ("<", ">", "&"):
            assert char not in node, f"HTML-special {char!r} in {ctx}: {node!r}"


def test_no_fixture_string_contains_html_chars() -> None:
    # TS-04-04: a durable guard — no emitted fixture string value contains '<', '>', or '&',
    # because Go's HTML-escaping remarshal would diverge from Python's json.dumps emit.
    for wire_name, raw in build_fixtures().items():
        _assert_no_html_chars(json.loads(raw), wire_name)


def test_agent_notification_forward_fixture_fully_populated() -> None:
    # TS-04-02: the optional `message` present and non-empty (no null/zero leaf so the Go
    # *string,omitempty field never drops on remarshal); plain-ASCII placeholders.
    raw = build_fixtures()["AgentNotificationForward"]
    assert raw.endswith(b"\n")
    parsed = json.loads(raw)
    _assert_no_zero_values(parsed, "AgentNotificationForward")
    assert parsed["message"] == "build finished"
    assert parsed["kind"] == "notification"


def _has_title_anywhere(node: Any) -> bool:
    """True if any node in the tree carries a 'title' key (the pydantic auto-title leak)."""
    if isinstance(node, dict):
        if "title" in node:
            return True
        return any(_has_title_anywhere(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_title_anywhere(item) for item in node)
    return False


def test_tool_defs_emitted_with_the_two_worker_tools_and_no_title(tmp_path: Path) -> None:
    # TS-04-03: tooldefs.json lists the worker's two tools and nothing else, each with name +
    # non-empty description + argumentSchema; the notification message arg carries the HTML
    # note and NO schema has a 'title' key ANYWHERE (root or per-property — the pydantic
    # auto-titles are fully stripped).
    write_artifacts(tmp_path)
    artifact = (tmp_path / "tooldefs.json").read_bytes()
    assert artifact.endswith(b"\n")
    defs = json.loads(artifact)
    by_name = {d["name"]: d for d in defs}
    assert set(by_name) == {"notification", "queue_resume_nudge"}
    assert all(d["description"] for d in defs)
    assert not any(_has_title_anywhere(d["argumentSchema"]) for d in defs)

    notification_schema = by_name["notification"]["argumentSchema"]
    message = notification_schema["properties"]["message"]
    assert "title" not in message
    assert "Telegram HTML-style markup may be used" in message["description"]

    assert by_name["queue_resume_nudge"]["argumentSchema"]["properties"] == {}


def test_tool_defs_emission_is_deterministic() -> None:
    # TS-04-03 (cont.): re-building the tool-defs artifact is byte-identical (idempotent).
    assert build_tool_defs() == build_tool_defs()


def test_tool_defs_embed_go_emitted_with_directive_marker_and_export(tmp_path: Path) -> None:
    # slice 022 CN-01: write_artifacts emits a generated Go embed shim alongside
    # tooldefs.json that //go:embeds the same-package canonical artifact and exposes its
    # bytes as the exported ToolDefsJSON []byte. The Python test asserts the SHAPE of the
    # emitted .go (directive / header marker / package / exported identifier), NOT decoded
    # bytes — the byte-level proof that the export equals the real tool defs lives in the
    # worker's Go advertised-tools test (out of scope here).
    write_artifacts(tmp_path)
    shim = (tmp_path / "tooldefs_gen.go").read_text(encoding="utf-8")

    # Generated-file header marker, attributed to the codegen that emits it.
    assert shim.startswith("// Code generated by tools/contracts_codegen, DO NOT EDIT.\n")
    # Same-package as the canonical artifact, so go:embed can reach it.
    assert "\npackage contracts\n" in shim
    # The embed directive over the same-package canonical tooldefs.json.
    assert "//go:embed tooldefs.json\n" in shim
    # The stable exported identifier the worker MCP import (contracts.ToolDefsJSON) binds to.
    assert "var ToolDefsJSON []byte\n" in shim


def test_tool_defs_embed_go_emission_is_deterministic(tmp_path: Path) -> None:
    # slice 022 CN-02: the shim content is a constant, so re-emitting into a fresh dir
    # yields the byte-identical .go (idempotent — the drift gate's invariant).
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    write_artifacts(dir_a)
    write_artifacts(dir_b)
    assert (dir_a / "tooldefs_gen.go").read_bytes() == (dir_b / "tooldefs_gen.go").read_bytes()


def test_reserved_ports_go_carries_the_contracts_own_ranges(tmp_path: Path) -> None:
    # The worker's own-ports test bounds its listeners by these constants, so they are the ranges
    # the model refuses and the controller hands out, and never second ones.
    write_artifacts(tmp_path)
    source = (tmp_path / "reservedports_gen.go").read_text(encoding="utf-8")
    assert source.startswith("// Code generated by tools/contracts_codegen, DO NOT EDIT.\n")
    assert "\npackage contracts\n" in source
    assert f"\tReservedPortFirst = {RESERVED_PORTS.start}\n" in source
    assert f"\tReservedPortLast  = {RESERVED_PORTS.stop - 1}\n" in source
    assert f"\tHttpsPortFirst = {HTTPS_PORTS.start}\n" in source
    assert f"\tHttpsPortLast  = {HTTPS_PORTS.stop - 1}\n" in source


# --- CN-03: fixture-coverage bijection guard (slice 061) --------------------------------


def _object_defs(defs: dict[str, Any]) -> set[str]:
    """The object-typed schema $defs. Enums carry `type == "string"` (the merged ProblemType
    def too), so filtering on `type == "object"` excludes them."""
    return {name for name, spec in defs.items() if spec.get("type") == "object"}


def _fixture_coverage_gaps(
    object_defs: set[str], fixture_names: set[str]
) -> tuple[set[str], set[str]]:
    """The two symmetric differences between the object-typed defs and the fixture keys:
    ``(defs_without_fixture, fixtures_without_def)``. A bijection holds iff both are empty.
    Pure — no schema build, no filesystem — so it is callable with real or doctored inputs."""
    return object_defs - fixture_names, fixture_names - object_defs


def test_fixture_coverage_is_a_bijection() -> None:
    # TS-02-01: every object-typed schema def has a full wire fixture AND every fixture maps to
    # an object def (44<->44), so a worker-subset model can never ship with zero wire-fidelity
    # coverage (the CN-03 blind spot the round-trip's both-directions guard never closed).
    object_defs = _object_defs(build_schema()["$defs"])
    defs_without_fixture, fixtures_without_def = _fixture_coverage_gaps(
        object_defs, set(FIXTURE_MODELS)
    )
    assert defs_without_fixture == set()
    assert fixtures_without_def == set()
    assert object_defs == set(FIXTURE_MODELS)
    assert len(object_defs) == 44


def test_fixture_coverage_gap_flags_def_without_fixture() -> None:
    # TS-02-02: a synthetic object def with no fixture is reported as missing-a-fixture — the
    # guard would fail (this exercises the failure path, not a vacuous pass).
    object_defs = _object_defs(build_schema()["$defs"]) | {"NewWorkerModel"}
    defs_without_fixture, fixtures_without_def = _fixture_coverage_gaps(
        object_defs, set(FIXTURE_MODELS)
    )
    assert defs_without_fixture == {"NewWorkerModel"}
    assert fixtures_without_def == set()


def test_fixture_coverage_gap_flags_fixture_without_def() -> None:
    # TS-02-03: a synthetic fixture name with no object def is reported as missing-a-def — the
    # other direction of the bijection guard.
    object_defs = _object_defs(build_schema()["$defs"])
    defs_without_fixture, fixtures_without_def = _fixture_coverage_gaps(
        object_defs, set(FIXTURE_MODELS) | {"OrphanFixture"}
    )
    assert fixtures_without_def == {"OrphanFixture"}
    assert defs_without_fixture == set()


# --- CN-05: omitempty non-Go-zero-default guard (slice 061) -----------------------------

# The worker INPUT/LOCAL closure — object defs the worker READS/PARSES but never marshals to a
# Pydantic consumer, so an omitempty-dropped Go-zero can never invert a non-zero Python default
# across a language boundary. Each entry's value is its one-line rationale. The MARSHALED set is
# derived fail-closed as (all object defs) MINUS these, so a newly-added worker-marshaled model
# is in-scope by default (it must be explicitly exempted to escape the guard).
WORKER_INPUT_LOCAL_EXEMPT: dict[str, str] = {
    "WorkerEnvConfig": "read-only per-env ConfigMap (controlPort=44555 default lives here)",
    "WorkerGithub": "nested in the read-only WorkerEnvConfig ConfigMap",
    "WorkerCodeTunnel": "read-only WorkerEnvConfig ConfigMap (autoStart=true default lives here)",
    "WorkerSshd": "nested in the read-only WorkerEnvConfig ConfigMap (the sshd block)",
    "WorkerHttpsPort": "nested in the read-only WorkerEnvConfig ConfigMap (httpsPorts)",
    "WorkerPreamble": "nested in the read-only WorkerEnvConfig ConfigMap",
    "InstructionSection": "nested in the read-only WorkerEnvConfig ConfigMap (instructionSections)",
    "SessionStartRequest": "a request body the worker PARSES, never emits",
    "HeadlessCreateRequest": "a create-headless request body the worker PARSES, never emits",
    "HeadlessSendRequest": "a send-a-turn request body the worker PARSES, never emits",
    "ProjectCommandRequest": "a run-a-project-command request body the worker PARSES, never emits",
    "SshdHostIdentity": "a push-the-host-identity PUT body the worker PARSES, never emits",
    "HttpsCertificate": "a push-the-certificate PUT body the worker PARSES, never emits",
    "RuntimeState": "local runtime-state.json the worker reads+writes, no cross-lang consumer",
    "SessionEntry": "a row of the local runtime-state.json (nested in RuntimeState)",
    "NudgeExclusion": "nested in a local runtime-state.json row (SessionEntry.nudgeExclusion)",
}


def _is_go_zero(value: object) -> bool:
    """True iff `value` is a Go zero for its wire type (false / 0 / '' / [] / {}). `bool` is
    tested BEFORE `int` because `isinstance(True, int)` is True; an unlisted type biases to
    non-zero (fail-closed). None cannot appear — `collapse_nullables` strips `default: null`."""
    if isinstance(value, bool):
        return value is False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return value == []
    if isinstance(value, dict):
        return value == {}
    return False


def _non_go_zero_default_fields(
    defs: dict[str, Any], exempt: dict[str, str]
) -> list[tuple[str, str, object]]:
    """For each MARSHALED object def (object defs minus `exempt`), report every property whose
    schema `default` is not Go-zero-equivalent — the silent value-inversion hazard on the Go
    omitempty remarshal. Pure — callable with real or doctored inputs."""
    violations: list[tuple[str, str, object]] = []
    for name, spec in defs.items():
        if spec.get("type") != "object" or name in exempt:
            continue
        for field, field_spec in spec.get("properties", {}).items():
            if isinstance(field_spec, dict) and "default" in field_spec:
                default = field_spec["default"]
                if not _is_go_zero(default):
                    violations.append((name, field, default))
    return violations


def test_is_go_zero_classifies_bool_before_int() -> None:
    # TS-03: bool is classified before int (isinstance(True, int) is True) — True is NOT a Go
    # zero, False is; the numeric, string, list, and dict zero literals classify as expected.
    assert _is_go_zero(False) is True
    assert _is_go_zero(True) is False
    assert _is_go_zero(0) is True
    assert _is_go_zero(1) is False
    assert _is_go_zero("") is True
    assert _is_go_zero("x") is False
    assert _is_go_zero([]) is True
    assert _is_go_zero(["x"]) is False
    assert _is_go_zero({}) is True
    assert _is_go_zero({"a": 1}) is False


def test_no_non_go_zero_default_on_marshaled_model() -> None:
    # TS-03-01: no worker-marshaled (output) object def carries a non-Go-zero default. The two
    # real non-Go-zero defaults (WorkerCodeTunnel.autoStart=true, WorkerEnvConfig.controlPort=
    # 44555) sit on EXEMPT input models; SetupStep.outputTail='' is Go-zero.
    defs = build_schema()["$defs"]
    assert _non_go_zero_default_fields(defs, WORKER_INPUT_LOCAL_EXEMPT) == []


def test_non_go_zero_default_flagged_on_non_exempt_model() -> None:
    # TS-03-02: a synthetic non-Go-zero default injected on a NON-exempt marshaled def
    # (TunnelStatus) is reported — the guard genuinely exercises the failure path.
    defs = copy.deepcopy(build_schema()["$defs"])
    defs["TunnelStatus"]["properties"]["url"]["default"] = "https://example"
    violations = _non_go_zero_default_fields(defs, WORKER_INPUT_LOCAL_EXEMPT)
    assert ("TunnelStatus", "url", "https://example") in violations


def test_non_go_zero_default_silenced_only_by_the_exemption() -> None:
    # TS-03-03: the SAME synthetic non-Go-zero default injected on an EXEMPT def (WorkerEnvConfig)
    # is NOT reported while the exemption holds — proving the exempt scoping is real, not a
    # blanket pass; drop the exemption and the identical default IS reported (so it is the
    # exemption, not a scanning gap, that silences it).
    defs = copy.deepcopy(build_schema()["$defs"])
    defs["WorkerEnvConfig"]["properties"]["cwd"]["default"] = "proj"
    assert _non_go_zero_default_fields(defs, WORKER_INPUT_LOCAL_EXEMPT) == []
    without = {k: v for k, v in WORKER_INPUT_LOCAL_EXEMPT.items() if k != "WorkerEnvConfig"}
    assert ("WorkerEnvConfig", "cwd", "proj") in _non_go_zero_default_fields(defs, without)


# --- CN-06: minimal / absent-optional fixture emission (slice 061) ----------------------


def _assert_no_present_null_or_empty_list(node: Any, ctx: str) -> None:
    """Assert no leaf is a present-null and no list is empty — the shapes Go's pointer /
    empty-slice omitempty would DROP on the remarshal, breaking the minimal round-trip's
    byte-equality. An empty object is allowed: an all-optional model's minimal fixture is
    legitimately {}."""
    if isinstance(node, dict):
        for value in node.values():
            assert value is not None, f"present-null in {ctx}"
            _assert_no_present_null_or_empty_list(value, ctx)
    elif isinstance(node, list):
        assert node != [], f"empty list in {ctx}"
        for item in node:
            _assert_no_present_null_or_empty_list(item, ctx)


def test_minimal_fixture_models_mirror_full_fixture_models() -> None:
    # TS-05-01: one minimal instance per full-fixture key (44<->44) — uniform coverage.
    assert set(MINIMAL_FIXTURE_MODELS) == set(FIXTURE_MODELS)
    assert len(MINIMAL_FIXTURE_MODELS) == 44


def test_minimal_fixtures_written_one_per_model(tmp_path: Path) -> None:
    # TS-05-01: write_artifacts emits exactly one testdata/minimal/<WireName>.json per key.
    write_artifacts(tmp_path)
    emitted = sorted(p.stem for p in (tmp_path / "testdata" / "minimal").glob("*.json"))
    assert emitted == sorted(FIXTURE_MODELS)


def test_minimal_fixtures_sorted_compact_and_drop_absent_optionals() -> None:
    # TS-05-02: every minimal fixture ends with a trailing newline, is sorted-key + compact (a
    # re-dump reproduces it), and OMITS absent optionals + empty-default lists (no present-null,
    # no empty list) so it matches the Go pointer/omitempty drop and round-trips byte-stable.
    for wire_name, raw in build_minimal_fixtures().items():
        assert raw.endswith(b"\n"), wire_name
        body = raw.rstrip(b"\n")
        assert b", " not in body and b": " not in body, wire_name
        parsed = json.loads(body)
        assert json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode() == body
        _assert_no_present_null_or_empty_list(parsed, wire_name)


def test_minimal_tunnel_status_is_inactive_state_only() -> None:
    # TS-05-03: the runtime-common inactive-tunnel minimal shape is exactly {"state":"inactive"}
    # with url / verificationUri / userCode / expiresAt ABSENT (omitted, not present-null).
    assert json.loads(build_minimal_fixtures()["TunnelStatus"]) == {"state": "inactive"}


def test_minimal_fixtures_exempt_from_no_zero_values_guard() -> None:
    # TS-05-04: the minimal set is deliberately EXEMPT from _assert_no_zero_values — an
    # all-optional model's minimal fixture is legitimately {} (WorkerPreamble), a zero-ish shape
    # that guard rejects. Prove the exemption is load-bearing: the {} minimal WOULD trip it, so
    # the minimal-set tests are kept separate from the full-fixture no-zero test.
    minimal = build_minimal_fixtures()
    assert json.loads(minimal["WorkerPreamble"]) == {}
    with pytest.raises(AssertionError):
        _assert_no_zero_values(json.loads(minimal["WorkerPreamble"]), "WorkerPreamble")
