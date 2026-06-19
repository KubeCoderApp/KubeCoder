#!/usr/bin/env python3
"""Worker contracts → Go codegen emitter (slice 001, D067).

Projects the worker's ``kubecoder_contracts`` subset into a normalized JSON Schema and
a set of fully-populated golden wire fixtures, both written into the committed Go
``contracts`` package directory. The schema is the true input to the pinned
``go-jsonschema`` generator; the fixtures back the Go round-trip wire-fidelity test. A CI
drift gate re-runs this emitter + the generator and fails the build on any diff, so the
Go side can never drift from the Python source of truth.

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
    ClaudeCodeStatus,
    GithubLevel,
    Problem,
    ProblemType,
    ReadyStep,
    ReadyzReport,
    RuntimeState,
    SessionEntry,
    SessionListResponse,
    SessionOpResult,
    SessionRegistryStatus,
    SessionState,
    SessionView,
    StepStatus,
    TunnelState,
    TunnelStatus,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
    WorkerStatus,
)

from .normalize import close_problem, collapse_nullables

# The six worker REST/input roots whose closure defines the worker contract subset.
# `models_json_schema` over these yields a 13-def closure; ProblemType is merged in
# separately (it is unreachable as a field type — Problem.type is `str`).
ROOT_MODELS: tuple[type[BaseModel], ...] = (
    ClaudeCodeStatus,
    ReadyzReport,
    TunnelStatus,
    WorkerStatus,
    WorkerEnvConfig,
    Problem,
    RuntimeState,
    SessionView,
    SessionListResponse,
    SessionOpResult,
)

# The root the generator walks from; a top-level `$ref` makes go-jsonschema emit every def.
SCHEMA_ROOT_REF = "#/$defs/WorkerStatus"

# Fully-populated instances of every worker contract MODEL type (enums need no fixture).
# Each field carries a NON-ZERO value so `omitempty` never drops it on the Go remarshal —
# that is what makes the round-trip byte-equality exercise tag + type fidelity. The enum
# fixtures use the non-trivial slugs (`in-progress`, `login_required`, a ProblemType kebab
# slug, a GithubLevel slug) so enum-identifier synthesis is proven on the wire.
_DT = "2026-06-19T12:34:56Z"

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
    "ClaudeCodeStatus": ClaudeCodeStatus(
        enabled=True,
        session_state="running",
        tmux_session="claude",
        session_id="sess-abc123",
        resumed_from="sess-prev99",
        last_activity_at=_DT,  # type: ignore[arg-type]
    ),
    "TunnelStatus": TunnelStatus(
        state=TunnelState.login_required,
        url="https://vscode.dev/tunnel/abc",
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
        expires_at=_DT,  # type: ignore[arg-type]
    ),
    "WorkerStatus": WorkerStatus(
        env_id="ns-proj-abc123",
        phase="ready",
        claude_code=ClaudeCodeStatus(
            enabled=True,
            session_state="running",
            tmux_session="claude",
            session_id="sess-abc123",
            resumed_from="sess-prev99",
            last_activity_at=_DT,  # type: ignore[arg-type]
        ),
        code_tunnel=TunnelStatus(
            state=TunnelState.login_required,
            url="https://vscode.dev/tunnel/abc",
            verification_uri="https://github.com/login/device",
            user_code="ABCD-1234",
            expires_at=_DT,  # type: ignore[arg-type]
        ),
    ),
    "WorkerGithub": WorkerGithub(level=GithubLevel.rw),
    "WorkerCodeTunnel": WorkerCodeTunnel(auto_start=True, tunnel_name="ns-proj-abc123"),
    "WorkerPreamble": WorkerPreamble(facts=["repo is a monorepo", "python 3.13"]),
    "WorkerEnvConfig": WorkerEnvConfig(
        env_id="ns-proj-abc123",
        cwd="proj",
        github=WorkerGithub(level=GithubLevel.rw),
        code_tunnel=WorkerCodeTunnel(auto_start=True, tunnel_name="ns-proj-abc123"),
        preamble=WorkerPreamble(facts=["repo is a monorepo", "python 3.13"]),
        setup=["uv sync", "pnpm install"],
        control_port=44555,
    ),
    "Problem": Problem(
        type=ProblemType.capability_unavailable.value,
        title="Capability unavailable",
        status=409,
        detail="the code-tunnel capability is not enabled for this env",
    ),
    "SessionEntry": SessionEntry(
        name="claude",
        session_id="sess-abc123",
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        status=SessionRegistryStatus.was_running,
    ),
    "RuntimeState": RuntimeState(
        sessions=[
            SessionEntry(
                name="claude",
                session_id="sess-abc123",
                cwd="proj",
                last_activity_at=_DT,  # type: ignore[arg-type]
                status=SessionRegistryStatus.was_running,
            ),
        ],
    ),
    # `summary` MUST be a non-empty string: the Go field is `*string,omitempty`, so a nil
    # (None) would be dropped on the remarshal and break byte-equality (the drift gate).
    "SessionView": SessionView(
        name="claude",
        state=SessionState.running,
        cwd="proj",
        last_activity_at=_DT,  # type: ignore[arg-type]
        summary="resume hint text",
    ),
    "SessionListResponse": SessionListResponse(
        sessions=[
            SessionView(
                name="claude",
                state=SessionState.running,
                cwd="proj",
                last_activity_at=_DT,  # type: ignore[arg-type]
                summary="resume hint text",
            ),
        ],
    ),
    "SessionOpResult": SessionOpResult(
        name="claude-2",
        state=SessionState.running,
        session_id="sess-new",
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


def write_artifacts(output_dir: Path) -> None:
    """Write the normalized schema + golden fixtures into ``output_dir``.

    The schema lands at ``<output_dir>/contracts.schema.json`` and the fixtures at
    ``<output_dir>/testdata/<wireName>.json``. The schema is pretty-printed with sorted
    keys + a trailing newline so re-emission is byte-identical (the gate's invariant).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    schema_text = json.dumps(build_schema(), indent=2, sort_keys=True) + "\n"
    (output_dir / "contracts.schema.json").write_text(schema_text, encoding="utf-8")

    testdata_dir = output_dir / "testdata"
    testdata_dir.mkdir(parents=True, exist_ok=True)
    for wire_name, payload in build_fixtures().items():
        (testdata_dir / f"{wire_name}.json").write_bytes(payload)


def default_output_dir() -> Path:
    """The committed Go contracts package dir, resolved relative to this file."""
    root = Path(__file__).resolve().parent.parent.parent
    return root / "worker" / "internal" / "contracts"


def main() -> int:
    write_artifacts(default_output_dir())
    return 0


if __name__ == "__main__":
    sys.exit(main())
