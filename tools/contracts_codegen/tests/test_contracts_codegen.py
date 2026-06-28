"""Tests for the worker contracts → Go codegen emitter (slice 001, D067).

Drives the in-memory builders (`build_schema` / `build_fixtures` / `build_tool_defs`) and
the `tmp_path` writer seam — no real repo path, no subprocess, no network. Reads
`kubecoder_contracts` live. Verifies the normalized projection (29 defs incl. ProblemType,
Problem closed, nullables collapsed, enum/alias slugs verbatim), determinism/idempotence,
the fully-populated fixtures, the union-escape guard, and the MCP tool-defs artifact.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tools.contracts_codegen.__main__ import (
    build_fixtures,
    build_schema,
    build_tool_defs,
    write_artifacts,
)
from tools.contracts_codegen.normalize import collapse_nullables

EXPECTED_DEFS = {
    "AgentNotificationForward",
    "ClaudeCodeStatus",
    "GithubLevel",
    "NotificationKind",
    "Problem",
    "ProblemType",
    "ReadyStep",
    "ReadyzReport",
    "RuntimeState",
    "SessionCwdsResponse",
    "SessionEntry",
    "SessionListResponse",
    "SessionOpResult",
    "SessionRegistryStatus",
    "SessionStartRequest",
    "SessionState",
    "SessionView",
    "SetupStatus",
    "SetupStep",
    "SetupStepStatus",
    "StepStatus",
    "TunnelState",
    "TunnelStatus",
    "WorkerClaudeCode",
    "WorkerCodeTunnel",
    "WorkerEnvConfig",
    "WorkerGithub",
    "WorkerPreamble",
    "WorkerStatus",
}

PROBLEM_TYPE_SLUGS = [
    "unauthenticated",
    "forbidden",
    "not-found",
    "validation-error",
    "namespace-not-whitelisted",
    "no-config",
    "admission-blocked",
    "conflict",
    "restart-required",
    "worker-unreachable",
    "capability-unavailable",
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


def test_schema_has_29_defs_including_problem_type() -> None:
    # TS-04-01: exactly 29 defs, exact key set incl. ProblemType (unreachable transitively),
    # the AgentNotificationForward + NotificationKind defs (slice 004), the
    # SetupStatus/SetupStep/SetupStepStatus closure reachable from WorkerStatus.setup (slice 005),
    # the WorkerClaudeCode def reachable from WorkerEnvConfig.claudeCode (slice 048), and the
    # SessionCwdsResponse + SessionStartRequest worker-closure shapes (slice 049).
    defs = build_schema()["$defs"]
    assert set(defs) == EXPECTED_DEFS
    assert len(defs) == 29


def test_problem_type_present_with_all_slugs() -> None:
    # TS-01-02: ProblemType carries all kebab slugs verbatim, in order (incl. the slice-006
    # `restart-required` slug).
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
    # claudeCode is NON-nullable (always present), so it is already a plain $ref — no anyOf
    # to collapse — but assert the projected shape stays a bare ref alongside codeTunnel.
    claude_code = defs["WorkerEnvConfig"]["properties"]["claudeCode"]
    assert claude_code == {"$ref": "#/$defs/WorkerClaudeCode"}


def test_enum_wire_values_verbatim() -> None:
    # TS-01-05: non-trivial enum slugs survive verbatim.
    defs = build_schema()["$defs"]
    assert "in-progress" in defs["StepStatus"]["enum"]
    assert "login_required" in defs["TunnelState"]["enum"]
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
    assert "autoStart" in defs["WorkerClaudeCode"]["properties"]
    assert "sessionState" in defs["ClaudeCodeStatus"]["properties"]
    assert "controlPort" in defs["WorkerEnvConfig"]["properties"]
    assert "codeTunnel" in defs["WorkerEnvConfig"]["properties"]
    assert "claudeCode" in defs["WorkerEnvConfig"]["properties"]
    assert "tunnelName" in defs["WorkerCodeTunnel"]["properties"]
    for key in ("verificationUri", "userCode", "expiresAt"):
        assert key in defs["TunnelStatus"]["properties"]


def test_emission_is_deterministic_and_idempotent(tmp_path: Path) -> None:
    # TS-01-07: re-emitting into a fresh dir yields byte-identical schema + fixtures.
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    write_artifacts(dir_a)
    write_artifacts(dir_b)

    assert (dir_a / "contracts.schema.json").read_bytes() == (
        dir_b / "contracts.schema.json"
    ).read_bytes()

    files_a = sorted(p.name for p in (dir_a / "testdata").iterdir())
    files_b = sorted(p.name for p in (dir_b / "testdata").iterdir())
    assert files_a == files_b
    for name in files_a:
        assert (dir_a / "testdata" / name).read_bytes() == (
            dir_b / "testdata" / name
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
    # TS-04-02: both optional fields present and non-empty (no null/zero leaf so the Go
    # *string,omitempty fields never drop on remarshal); plain-ASCII placeholders.
    raw = build_fixtures()["AgentNotificationForward"]
    assert raw.endswith(b"\n")
    parsed = json.loads(raw)
    _assert_no_zero_values(parsed, "AgentNotificationForward")
    assert parsed["message"] == "build finished"
    assert parsed["sessionName"] == "claude"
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


def test_tool_defs_emitted_with_two_tools_and_no_title(tmp_path: Path) -> None:
    # TS-04-03: tooldefs.json lists notification + clear, each with name + non-empty
    # description + argumentSchema; the notification message arg carries the HTML note and
    # the derived schema has NO 'title' key ANYWHERE (root or per-property — the pydantic
    # auto-titles are fully stripped); the clear arg schema is the empty closed object.
    write_artifacts(tmp_path)
    artifact = (tmp_path / "tooldefs.json").read_bytes()
    assert artifact.endswith(b"\n")
    defs = json.loads(artifact)
    by_name = {d["name"]: d for d in defs}
    assert set(by_name) == {"notification", "clear"}
    assert all(d["description"] for d in defs)

    notification_schema = by_name["notification"]["argumentSchema"]
    assert not _has_title_anywhere(notification_schema)
    message = notification_schema["properties"]["message"]
    assert "title" not in message
    assert "Telegram HTML-style markup may be used" in message["description"]

    assert by_name["clear"]["argumentSchema"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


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
