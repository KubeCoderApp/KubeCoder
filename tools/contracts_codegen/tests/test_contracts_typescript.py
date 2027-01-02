"""Tests for the wire contracts → TypeScript projection (slice 186).

Drives the in-memory builder (`build_typescript_declarations`), the pure renderer
(`render_declarations`) and the `tmp_path` writer seam — no real repo path, no subprocess, no
`node_modules`. Reads `kubecoder_contracts` live.

What is pinned here is where a TypeScript projection can quietly diverge from the contract:
the root closure, presence vs nullability as two independent axes, the open `Problem` against
the closed `CamelModel`s, enum slugs, `date-time`, arrays, and the camelCase wire names. That the
emitted text is valid TypeScript is a compiler's job, not this suite's — a separate `tsc` step in
the same gate proves it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tools.contracts_codegen.__main__ import (
    ROOT_MODELS,
    TS_ROOT_MODELS,
    build_typescript_declarations,
    write_typescript_artifacts,
)
from tools.contracts_codegen.typescript import render_declarations

# The full transitive closure of TS_ROOT_MODELS, unpruned. NOT scoped to the members either
# extension reads today: `Environment`'s controller-side companions (EnvIssue, Capabilities,
# Storage, …) come along by construction and cost nothing but file size. One projection serves
# both consumers, so a shape only the desktop extension reads is declared in the in-pod artifact
# too — that is the trade the single root tuple makes.
EXPECTED_TS_DEFS = {
    "Capabilities",
    "CapacityEnvironment",
    "CapacityExemptCapability",
    "CapacityView",
    "ClientEnrollmentStatus",
    "ClientEnrollmentTicket",
    "CodeTunnelCapability",
    "CreateEnvironmentRequest",
    "DeclaredRepo",
    "EditorCapability",
    "EditorCapabilityState",
    "Endpoints",
    "EnrollClientRequest",
    "EnrollmentState",
    "EnvIssue",
    "EnvMode",
    "EnvStatus",
    "Environment",
    "EnvironmentGone",
    "EnvironmentListResponse",
    "EnvironmentSessions",
    "ExposedPort",
    "FleetAdminCapability",
    "GithubCapability",
    "GithubLevel",
    "InstructionSection",
    "IssueSeverity",
    "ListResponse_RepoItem_",
    "ListResponse_ScoredRepoItem_",
    "PodInfo",
    "Port",
    "PortType",
    "Problem",
    "RenameEnvironmentRequest",
    "RepoItem",
    "SambaCapability",
    "ScoredRepoItem",
    "ServiceStatus",
    "ServiceTermination",
    "SessionCwdsResponse",
    "SessionListResponse",
    "SessionMode",
    "SessionOpResult",
    "SessionStartRequest",
    "SessionState",
    "SessionView",
    "SetupStatus",
    "SetupStep",
    "SetupStepStatus",
    "SshdCapability",
    "SshdState",
    "Storage",
    "Timer",
    "TimerFailure",
    "TimerFailureOutcome",
    "TimerFailureReason",
    "TimerForcedStop",
    "TimerGone",
    "TimerJudgedEnvironment",
    "TimerRunning",
    "TimerSuccess",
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
}

_DECLARATION_RE = re.compile(r"^export (?:interface|type) (\w+)\b", re.MULTILINE)


@pytest.fixture(scope="module")
def declarations() -> str:
    return build_typescript_declarations().decode("utf-8")


@pytest.fixture(scope="module")
def blocks(declarations: str) -> dict[str, str]:
    """The rendered file split into its per-def blocks, keyed by declared name.

    Blocks are separated by a blank line and nothing inside one is blank (a JSDoc's own empty
    lines carry the ` *` prefix), so splitting on `\\n\\n` decomposes the file exactly."""
    found = {}
    for block in declarations.split("\n\n")[1:]:
        match = _DECLARATION_RE.search(block)
        assert match, f"block declares nothing:\n{block}"
        found[match.group(1)] = block
    return found


# --- the root set and its closure --------------------------------------------------------


def test_roots_are_the_shared_consumer_set_and_not_the_worker_subset() -> None:
    # The projection carries its OWN roots tuple, and ONE of them for both consumers: the in-pod
    # extension's session/env-config shapes and the desktop extension's surface-① shapes are roots
    # of the same closure. The generic list envelope is rooted per element type — pydantic names
    # each parameterization on its own, which is where `ListResponse_RepoItem_` comes from; the
    # fleet answers its own envelope instead, so `ListResponse[Environment]` is not a root.
    assert [model.__name__ for model in TS_ROOT_MODELS] == [
        "EnvironmentListResponse",
        "ListResponse[RepoItem]",
        "ListResponse[ScoredRepoItem]",
        "Environment",
        "EnvironmentGone",
        "EnvironmentSessions",
        "CreateEnvironmentRequest",
        "RenameEnvironmentRequest",
        "CapacityView",
        "TunnelStatus",
        "SessionListResponse",
        "SessionView",
        "SessionStartRequest",
        "SessionOpResult",
        "SessionCwdsResponse",
        "EnrollClientRequest",
        "ClientEnrollmentTicket",
        "ClientEnrollmentStatus",
        "Timer",
        "TimerGone",
        "Problem",
        "WorkerEnvConfig",
    ]
    # Everything the worker subset does not carry is controller-side — surface ① shapes no worker
    # route ever serves, which is why this tuple cannot be derived from ROOT_MODELS.
    assert sorted(model.__name__ for model in set(TS_ROOT_MODELS) - set(ROOT_MODELS)) == [
        "CapacityView",
        "ClientEnrollmentStatus",
        "ClientEnrollmentTicket",
        "CreateEnvironmentRequest",
        "EnrollClientRequest",
        "Environment",
        "EnvironmentGone",
        "EnvironmentListResponse",
        "EnvironmentSessions",
        "ListResponse[RepoItem]",
        "ListResponse[ScoredRepoItem]",
        "RenameEnvironmentRequest",
        "Timer",
        "TimerGone",
    ]


def test_projection_declares_the_full_closure_exactly_once(blocks: dict[str, str]) -> None:
    assert set(blocks) == EXPECTED_TS_DEFS


def test_the_generic_list_envelope_projects_once_per_element_type(blocks: dict[str, str]) -> None:
    # `ListResponse[T]` is the one generic in the closure, and surface ① returns it for two element
    # types. Pydantic names each parameterization on its own, so each lands as its own def carrying
    # a typed `items` — nothing here is a hand-written `{ items: T[] }` at a call site.
    assert blocks["ListResponse_RepoItem_"].endswith(
        "export interface ListResponse_RepoItem_ {\n  items?: RepoItem[];\n}"
    )
    assert "  items?: ScoredRepoItem[];" in blocks["ListResponse_ScoredRepoItem_"]


def test_the_fleet_envelope_carries_the_class_the_generic_one_cannot(
    blocks: dict[str, str],
) -> None:
    # The fleet list is the one route whose envelope also names what the controller could not
    # project, so the desktop reads `unprojectable` beside `items` off a declaration of its own —
    # putting that env-only class on the shared generic would land it on the repo routes too.
    assert blocks["EnvironmentListResponse"].endswith(
        "export interface EnvironmentListResponse {\n  items?: Environment[];\n"
        "  unprojectable?: string[];\n}"
    )
    assert "ListResponse_Environment_" not in blocks


def test_projection_excludes_the_worker_only_and_go_only_defs(
    declarations: str, blocks: dict[str, str]
) -> None:
    # Not ROOT_MODELS' closure: worker status/headless shapes are not read-side extension shapes.
    for absent in ("WorkerStatus", "StatusSnapshot", "HeadlessCreateRequest", "SessionEntry"):
        assert f"export interface {absent} " not in declarations
    # `ProblemType` is a GO-side merge (build_schema pulls it in because go-jsonschema would
    # otherwise never see it); it is unreachable from the models, so the closure excludes it and
    # `Problem.type` stays the `string` the contract declares.
    assert "ProblemType" not in declarations
    assert "  type: string;" in blocks["Problem"]


def test_ad_hoc_worker_shapes_stay_out(declarations: str) -> None:
    # Neither the open-session SSE frame nor the viewer report has a contracts model, and this
    # slice adds none — so no member of either can appear in the projection.
    for absent in ("windowId", "launchId", "pids"):
        assert absent not in declarations


# --- presence and nullability, the two independent axes ----------------------------------


def test_presence_comes_from_the_required_set(blocks: dict[str, str]) -> None:
    # SessionView's seven required fields carry no `?`; its one optional (slice 215) carries both
    # `?` and the null branch — presence and nullability on the same interface.
    assert blocks["SessionView"].endswith(
        "export interface SessionView {\n"
        "  name: string;\n"
        "  title: string;\n"
        "  state: SessionState;\n"
        "  mode: SessionMode;\n"
        "  cwd: string;\n"
        "  lastActivityAt: string;\n"
        "  working: boolean;\n"
        "  sessionId?: string | null;\n"
        "}"
    )
    # WorkerEnvConfig's three required fields are present; its defaulted ones are optional.
    assert "  envId: string;" in blocks["WorkerEnvConfig"]
    assert "  cwd: string;" in blocks["WorkerEnvConfig"]
    assert "  github: WorkerGithub;" in blocks["WorkerEnvConfig"]
    assert "  controlPort?: number;" in blocks["WorkerEnvConfig"]
    assert "  imageBuilder?: boolean;" in blocks["WorkerEnvConfig"]


def test_a_def_with_no_required_key_types_every_field_optional(blocks: dict[str, str]) -> None:
    # SessionListResponse carries no `required` key at all, so `sessions` is optional — which is
    # what the worker's `omitempty` on that field and the bare `{}` the extension already handles
    # actually put on the wire. Declaring it present would be the silent drift this slice closes.
    assert "  sessions?: SessionView[];" in blocks["SessionListResponse"]


def test_nullable_fields_keep_the_null_branch(blocks: dict[str, str]) -> None:
    # `collapse_nullables` does NOT run on this path: TypeScript renders the idiom natively, so a
    # nullable field is `X | null` rather than the non-nullable `X` the Go projection carries.
    assert "  name?: string | null;" in blocks["Environment"]
    assert "  pod?: PodInfo | null;" in blocks["Environment"]
    assert "  statusReason?: string | null;" in blocks["Environment"]


def test_presence_and_nullability_are_independent(blocks: dict[str, str]) -> None:
    # The two axes cross freely: an optional field may or may not carry a null branch, and a
    # required one is not thereby non-nullable — presence is read off `required`, nothing else.
    assert "  severity: IssueSeverity;" in blocks["EnvIssue"]  # required, non-nullable
    assert "  detail?: string | null;" in blocks["EnvIssue"]  # optional, nullable
    assert "  restartCount?: number;" in blocks["PodInfo"]  # optional, non-nullable
    assert "  phase: string;" in blocks["PodInfo"]  # required, non-nullable


# --- the open Problem against the closed CamelModels --------------------------------------


def test_problem_is_open_and_the_camel_models_are_not(blocks: dict[str, str]) -> None:
    # `close_problem` does NOT run on this path: Problem is `extra="allow"`, so it projects an
    # index signature. Every named property type is assignable to `unknown`, so the two coexist.
    assert blocks["Problem"].endswith(
        "export interface Problem {\n"
        "  type: string;\n"
        "  title: string;\n"
        "  status: number;\n"
        "  detail?: string | null;\n"
        "  [key: string]: unknown;\n"
        "}"
    )
    for closed in ("SessionView", "Environment", "WorkerEnvConfig", "EnvIssue"):
        assert "[key: string]" not in blocks[closed]


# --- enums, date-time, arrays, wire names -------------------------------------------------


def test_enums_render_as_literal_unions_with_verbatim_slugs(blocks: dict[str, str]) -> None:
    assert blocks["SessionState"].endswith('export type SessionState = "running" | "stopped";')
    # The non-trivial slugs: hyphenated, underscored, and one carrying a `/`.
    assert '"awaiting-identity"' in blocks["SshdState"]
    assert '"login_required"' in blocks["TunnelState"]
    assert blocks["PortType"].endswith(
        'export type PortType = "http" | "https" | "tcp" | "udp" | "tcp/udp";'
    )


def test_date_time_fields_render_as_string(blocks: dict[str, str]) -> None:
    # A `date-time` is an ISO-8601 string on the wire; nullable ones keep their null branch.
    assert "  createdAt: string;" in blocks["Environment"]
    assert "  lastActivityAt: string;" in blocks["SessionView"]
    assert "  time?: string | null;" in blocks["EnvIssue"]
    assert "  startedAt?: string | null;" in blocks["PodInfo"]


def test_arrays_render_as_element_arrays(blocks: dict[str, str]) -> None:
    assert "  issues?: EnvIssue[];" in blocks["Environment"]
    assert "  packages?: string[];" in blocks["WorkerEnvConfig"]
    assert "  authorizedKeys: string[];" in blocks["WorkerSshd"]


def test_wire_names_are_the_camel_case_aliases(declarations: str, blocks: dict[str, str]) -> None:
    # The projection is `by_alias`, so it carries the camelCase names the extension reads off the
    # wire — including the one explicit alias that is not plain camelCase.
    assert "  envId: string;" in blocks["Environment"]
    assert "  loadBalancerIP?: string | null;" in blocks["Endpoints"]
    assert "  instructionSections?: InstructionSection[];" in blocks["WorkerEnvConfig"]
    # No snake_case field name survives anywhere. Docstring prose legitimately names Python
    # attributes, so this reads property declarations only.
    snake = [line for line in declarations.splitlines() if re.match(r"^  [a-z][a-zA-Z0-9]*_", line)]
    assert snake == []


# --- the artifact and its writer seam -----------------------------------------------------


def test_declarations_carry_the_do_not_edit_marker(declarations: str) -> None:
    assert declarations.startswith("// Code generated by tools/contracts_codegen, DO NOT EDIT.\n")
    assert declarations.endswith("}\n")


def test_emission_is_deterministic_and_written_as_the_single_artifact(tmp_path: Path) -> None:
    assert build_typescript_declarations() == build_typescript_declarations()
    write_typescript_artifacts(tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["contracts.d.ts"]
    assert (tmp_path / "contracts.d.ts").read_bytes() == build_typescript_declarations()


# --- the renderer's own edges -------------------------------------------------------------


def test_renderer_raises_on_a_def_shape_it_cannot_project() -> None:
    with pytest.raises(ValueError, match="Thing: unsupported def shape"):
        render_declarations({"Thing": {"type": "string"}})


def test_renderer_raises_on_a_field_shape_it_cannot_project() -> None:
    # A free-form `Any` field would silently become `unknown` under a permissive renderer; it
    # raises instead, so a contracts change this projection cannot carry reds the emitter.
    with pytest.raises(ValueError, match="Thing: unsupported schema shape"):
        render_declarations({"Thing": {"type": "object", "properties": {"blob": {}}}})


def test_renderer_raises_on_a_schema_valued_additional_properties() -> None:
    # A `RootModel[dict[str, X]]` emits `additionalProperties` as a schema. Widening it to
    # `[key: string]: unknown` would drop the declared value type silently; only the open-model
    # `True` projects to an index signature.
    with pytest.raises(ValueError, match="Thing: unsupported additionalProperties"):
        render_declarations(
            {"Thing": {"type": "object", "additionalProperties": {"type": "string"}}}
        )


def test_renderer_raises_on_a_ref_outside_defs() -> None:
    with pytest.raises(ValueError, match="unsupported \\$ref"):
        render_declarations(
            {"Thing": {"type": "object", "properties": {"other": {"$ref": "other.json#/X"}}}}
        )


def test_renderer_parenthesizes_a_nullable_array_element() -> None:
    rendered = render_declarations(
        {
            "Thing": {
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    }
                },
            }
        }
    )
    assert "  items: (string | null)[];" in rendered


def test_renderer_quotes_a_property_name_that_is_not_an_identifier() -> None:
    rendered = render_declarations(
        {"Thing": {"type": "object", "properties": {"content-type": {"type": "string"}}}}
    )
    assert '  "content-type"?: string;' in rendered


def test_renderer_escapes_a_comment_terminator_in_a_description() -> None:
    # An unescaped `*/` would close the JSDoc early and leave the rest of the docstring as code.
    rendered = render_declarations(
        {"Thing": {"type": "object", "description": "a /* b */ c", "properties": {}}}
    )
    assert " * a /* b *\\/ c" in rendered
    assert "*/ c" not in rendered
