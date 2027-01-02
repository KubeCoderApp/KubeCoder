"""The local mirror of CI's contracts drift gate (slice 149, #398).

CI re-emits the artifacts, re-runs the pinned Go generator and fails on any staged diff
(`Jenkinsfile`, the `Validate contracts` stage). A controller- or bot-scoped agent editing a
worker-closure model never runs that, so the drift survives until the push bounces. This mirror
re-emits into a tmpdir and compares against the committed `worker/internal/contracts/`, in the
root pytest run that agent already does.

The emitter's SECOND projection — the TypeScript declarations (slice 186) — is mirrored here too,
and byte-compared rather than checked structurally: those declarations are emitted directly by this
repo's own renderer, so there is no third-party generator this suite cannot run. That projection has
TWO committed consumers since slice 181 (the in-pod extension and the desktop one), so its half of
this mirror enumerates `default_typescript_output_dirs()` rather than naming a directory: a consumer
the emitter writes and nobody asserts would drift silently while this suite stayed green. Proving an
emitted file is valid TypeScript is a separate `tsc` step per consumer in the same gate, not this
suite's job.

This suite does not reproduce the CI gate on its own. `contracts_gen.go` comes from the pinned
`go-jsonschema@v0.22.0`, which this suite cannot run, so that file is checked HERE for FIELD
CORRESPONDENCE only. Everything past the field names — types, pointer-ness, `omitempty`, enum
value sets, doc comments — plus the `gofmt` / `go vet` / `go test` passes is the worker
component's half of the same gate (#421): `kc project test --project worker` re-runs the pinned
generator to a temp path and diffs it against the committed file. The two halves together match
CI, which is why the failure hint still names BOTH regeneration commands — a reader who runs only
the Python one takes this suite back to green over a still-stale projection.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tools.contracts_codegen import __main__ as contracts_main
from tools.contracts_codegen.__main__ import (
    build_schema,
    build_typescript_declarations,
    default_output_dir,
    default_typescript_output_dirs,
    main,
    write_artifacts,
    write_typescript_artifacts,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Named on every failure: the mirror covers one of the recipe's two commands, so pointing at the
# Python step alone would walk the reader into a green suite over a stale contracts_gen.go (V05).
_REGEN_HINT = (
    "Regenerate the Go contracts and commit them — BOTH commands, per\n"
    "packages/kubecoder-contracts/docs/go-codegen.md. The Python step alone takes this test\n"
    "green while leaving contracts_gen.go stale, which still bounces off\n"
    "`kc project test --project worker` and CI:\n"
    "  uv run --no-sync python -m tools.contracts_codegen        # from the repo root\n"
    "  cd worker && go install github.com/atombender/go-jsonschema@v0.22.0\n"
    "  go-jsonschema --only-models --tags json -p contracts \\\n"
    "      -o internal/contracts/contracts_gen.go internal/contracts/contracts.schema.json"
)

# The COMMITTED side only. worker/internal/contracts/ mixes the emitter's output with
# hand-maintained neighbours (contracts_gen.go, which answers to the structural check below and to
# nothing else here, and contracts_roundtrip_test.go) and carries no marker to tell the two apart,
# so the committed side is read through this list to keep those from reading as surplus. The
# emitted side is NOT filtered — a fresh tmpdir holds exactly what write_artifacts wrote. Give the
# emitter a further output kind and it reads as `missing` until it is both committed and named
# here; that nag is the point, and the alternative is an output kind silently unchecked on both
# sides while CI's staged diff still bounces the push.
_COMMITTED_FILES = (
    "contracts.schema.json",
    "reservedports_gen.go",
    "tooldefs.json",
    "tooldefs_gen.go",
)
_COMMITTED_GLOBS = ("testdata/*.json", "testdata/minimal/*.json")


def _collect_committed_artifacts(root: Path) -> dict[str, bytes]:
    """The emitter-owned files under a committed `root`, keyed by posix path relative to it.

    A missing `root` yields an empty mapping rather than raising, so an absent or unreadable
    committed directory surfaces as every artifact missing — never as a skip."""
    collected: dict[str, bytes] = {}
    for name in _COMMITTED_FILES:
        path = root / name
        if path.is_file():
            collected[name] = path.read_bytes()
    for pattern in _COMMITTED_GLOBS:
        for path in sorted(root.glob(pattern)):
            collected[path.relative_to(root).as_posix()] = path.read_bytes()
    return collected


# The TypeScript half's committed side. Scoped by GLOB rather than by name so a declarations file
# the emitter no longer produces still reads as surplus, while a hand-maintained neighbour in that
# directory (the tsconfig the `tsc` check needs) does not. Walked RECURSIVELY, matching the emitted
# side's `rglob`: a stale declarations file in a subdirectory is exactly what the surplus report is
# for, and the pattern still ends in `.d.ts`, so nothing hand-maintained is caught either way.
_TS_COMMITTED_GLOB = "*.d.ts"

# The TypeScript projection is emitted directly, so one command is the whole recipe — unlike the Go
# half there is no second step a reader can skip into a falsely green suite.
_TS_REGEN_HINT = (
    "Regenerate the TypeScript declarations and commit them:\n"
    "  uv run --no-sync python -m tools.contracts_codegen        # from the repo root"
)


def _collect_committed_declarations(root: Path) -> dict[str, bytes]:
    """The committed TypeScript declarations under `root`, keyed by posix path relative to it.

    A missing `root` yields an empty mapping rather than raising — same reason as the Go
    collector's: an absent committed directory must surface as every artifact missing."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob(_TS_COMMITTED_GLOB))
    }


def _collect_all_files(root: Path) -> dict[str, bytes]:
    """Every file under `root`, keyed by posix path relative to it — no filter."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _artifact_drift(
    emitted: dict[str, bytes], committed: dict[str, bytes]
) -> tuple[list[str], list[str], list[str]]:
    """`(changed, missing, surplus)` between a fresh emission and the committed copies.

    Both directions, as CI's staged diff has them: `missing` is an emitted artifact nobody
    committed (a new model's fixture), `surplus` a committed artifact the emitter no longer
    produces (a deleted model's). Pure — callable with real or doctored inputs."""
    changed = sorted(name for name, blob in emitted.items() if committed.get(name, blob) != blob)
    missing = sorted(set(emitted) - set(committed))
    surplus = sorted(set(committed) - set(emitted))
    return changed, missing, surplus


_GO_STRUCT_RE = re.compile(r"^type (\w+) struct \{\n(.*?)^\}$", re.MULTILINE | re.DOTALL)
_GO_JSON_TAG_RE = re.compile(r'`json:"([^",]+)')


def _go_struct_fields(source: str) -> dict[str, set[str]]:
    """The wire field names per Go struct, read off the `json:"…"` tags of the projection.

    Enums project to a string type plus constants, not a struct, so they never match."""
    return {
        match.group(1): {tag.group(1) for tag in _GO_JSON_TAG_RE.finditer(match.group(2))}
        for match in _GO_STRUCT_RE.finditer(source)
    }


def _schema_object_fields(defs: dict[str, Any]) -> dict[str, set[str]]:
    """The declared field names per object-typed schema def. Enums carry `type == "string"`
    (the merged ProblemType def too) and carry no fields, so filtering on `type == "object"`
    draws the same line the fixture-coverage guard's `_object_defs` does."""
    return {
        name: set(spec.get("properties", {}))
        for name, spec in defs.items()
        if spec.get("type") == "object"
    }


def _projection_field_drift(
    schema_fields: dict[str, set[str]], go_fields: dict[str, set[str]]
) -> tuple[list[str], list[str]]:
    """`(unprojected, unbacked)` as `Def.field` names: schema fields no Go struct tag claims, and
    struct tags that answer to no schema field. A def with no struct at all reports every one of
    its fields as unprojected. Pure — callable with real or doctored inputs."""
    unprojected = [
        f"{name}.{field}"
        for name, fields in schema_fields.items()
        for field in fields - go_fields.get(name, set())
    ]
    unbacked = [
        f"{name}.{tag}"
        for name, tags in go_fields.items()
        for tag in tags - schema_fields.get(name, set())
    ]
    return sorted(unprojected), sorted(unbacked)


def _committed_projection_source() -> str:
    return (default_output_dir() / "contracts_gen.go").read_text(encoding="utf-8")


# The one committed field declaration the structural doctoring rewrites, asserted unique before
# every substitution so a future projection change cannot quietly turn a doctoring test into a
# vacuous pass.
_DOCTOR_ANCHOR = 'TunnelName string `json:"tunnelName"`'


def _doctored_projection_source(replacement: str) -> str:
    source = _committed_projection_source()
    assert source.count(_DOCTOR_ANCHOR) == 1
    return source.replace(_DOCTOR_ANCHOR, replacement)


def _fresh_emission(
    into: Path, write: Callable[[Path], None] = write_artifacts
) -> dict[str, bytes]:
    """The emitted side as the mirror reads it: emit, then walk unfiltered.

    `write` is the seam the planted-output-kind test stands an emitter with a further output kind
    into, so that test bites on this reader."""
    write(into)
    return _collect_all_files(into)


def _committed_copy(into: Path, source: Path) -> Path:
    """A throwaway copy of a committed artifact directory, safe to doctor."""
    shutil.copytree(source, into)
    return into


# --- V02 / V06 / V08: the byte gate over everything the emitter writes -------------------


def test_committed_artifacts_match_a_fresh_emission(tmp_path: Path) -> None:
    # V01/V02: the mirror proper. Every artifact write_artifacts emits — the schema, tooldefs.json
    # and its embed shim, and both fixture sets — is committed byte-identical, with nothing
    # committed that the emitter no longer produces. This is also where the surplus scoping is
    # proven on the real tree: contracts_gen.go and contracts_roundtrip_test.go live in that
    # directory and do not read as surplus.
    committed_dir = default_output_dir()
    assert committed_dir.is_dir(), f"{committed_dir} is missing.\n{_REGEN_HINT}"
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted"), _collect_committed_artifacts(committed_dir)
    )
    assert (changed, missing, surplus) == ([], [], []), (
        f"contracts drift — differs: {changed}; emitted but not committed: {missing}; "
        f"committed but no longer emitted: {surplus}\n"
        "A file that IS committed and still reads as missing is a new output kind: name it in "
        f"_COMMITTED_FILES / _COMMITTED_GLOBS in this file.\n{_REGEN_HINT}"
    )


def test_an_emitted_output_kind_the_committed_list_omits_reads_as_missing(tmp_path: Path) -> None:
    # V02: a further output kind added to write_artifacts — a testdata/edge/ set, a second
    # top-level artifact — reds as `missing` until it is committed and named on the committed side
    # (see _COMMITTED_FILES).
    def _write_a_further_output_kind(output_dir: Path) -> None:
        write_artifacts(output_dir)
        (output_dir / "testdata" / "edge").mkdir()
        (output_dir / "testdata" / "edge" / "Thing.json").write_bytes(b"{}\n")
        (output_dir / "second_gen.go").write_bytes(b"package contracts\n")

    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", _write_a_further_output_kind),
        _collect_committed_artifacts(default_output_dir()),
    )
    assert missing == ["second_gen.go", "testdata/edge/Thing.json"]
    assert (changed, surplus) == ([], [])


def test_emitting_leaves_the_committed_artifacts_untouched(tmp_path: Path) -> None:
    # V06: write_artifacts honours its output_dir seam, so the mirror can never silently repair
    # the drift it exists to report. Only main() writes to default_output_dir(). Compared over the
    # whole committed directory, hand-maintained neighbours included.
    before = _collect_all_files(default_output_dir())
    write_artifacts(tmp_path)
    assert _collect_all_files(default_output_dir()) == before


def test_absent_committed_directory_reports_every_artifact_missing(tmp_path: Path) -> None:
    # V08: no skip guard. An unreadable or absent committed directory reds the gate with every
    # emitted artifact missing — silent-green is the one outcome that makes the mirror worthless.
    _, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted"), _collect_committed_artifacts(tmp_path / "absent")
    )
    assert "contracts.schema.json" in missing
    assert "testdata/minimal/SessionEntry.json" in missing
    assert surplus == []


# --- V07: each artifact drift shape reds -------------------------------------------------


def test_artifact_drift_flags_a_changed_artifact(tmp_path: Path) -> None:
    # V07: the everyday shape — a contracts model edited without a regen, so a committed artifact
    # no longer matches the emission.
    doctored = _committed_copy(tmp_path / "committed", default_output_dir())
    (doctored / "testdata" / "SessionEntry.json").write_bytes(b"{}\n")
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted"), _collect_committed_artifacts(doctored)
    )
    assert changed == ["testdata/SessionEntry.json"]
    assert (missing, surplus) == ([], [])


def test_artifact_drift_flags_an_emitted_artifact_that_was_never_committed(
    tmp_path: Path,
) -> None:
    # V07: a new model's fixture the author forgot to commit — the direction a plain `git diff`
    # misses and CI's staging step exists to catch.
    doctored = _committed_copy(tmp_path / "committed", default_output_dir())
    (doctored / "testdata" / "minimal" / "SessionEntry.json").unlink()
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted"), _collect_committed_artifacts(doctored)
    )
    assert missing == ["testdata/minimal/SessionEntry.json"]
    assert (changed, surplus) == ([], [])


def test_artifact_drift_flags_a_committed_artifact_the_emitter_no_longer_produces(
    tmp_path: Path,
) -> None:
    # V07: the other direction — a fixture left behind by a deleted model.
    doctored = _committed_copy(tmp_path / "committed", default_output_dir())
    (doctored / "testdata" / "DeletedModel.json").write_bytes(b"{}\n")
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted"), _collect_committed_artifacts(doctored)
    )
    assert surplus == ["testdata/DeletedModel.json"]
    assert (changed, missing) == ([], [])


# --- V03 / V07: the structural check over contracts_gen.go -------------------------------


def test_committed_projection_carries_every_schema_field() -> None:
    # V03: every field of every object def in the FRESHLY EMITTED schema (build_schema is what
    # write_artifacts serializes) has a matching Go struct tag in the committed projection, and
    # every struct tag answers to a schema field — so a renamed, added or removed contracts field
    # nobody regenerated reds here, without needing the pinned go-jsonschema. Struct-name equality
    # is asserted too, so a whole missing or stale struct cannot hide behind an empty field set.
    schema_fields = _schema_object_fields(build_schema()["$defs"])
    go_fields = _go_struct_fields(_committed_projection_source())
    assert set(go_fields) == set(schema_fields), (
        f"projection structs vs object defs — only in Go: "
        f"{sorted(set(go_fields) - set(schema_fields))}; only in the schema: "
        f"{sorted(set(schema_fields) - set(go_fields))}\n{_REGEN_HINT}"
    )
    unprojected, unbacked = _projection_field_drift(schema_fields, go_fields)
    assert (unprojected, unbacked) == ([], []), (
        f"contracts_gen.go field drift — no struct tag: {unprojected}; "
        f"no schema field: {unbacked}\n{_REGEN_HINT}"
    )


def test_projection_drift_flags_a_schema_field_no_struct_tag_claims() -> None:
    # V07: a field the schema declares that the committed projection does not carry — the shape a
    # contracts model gaining a field without a regen produces.
    go_fields = _go_struct_fields(_doctored_projection_source(""))
    unprojected, unbacked = _projection_field_drift(
        _schema_object_fields(build_schema()["$defs"]), go_fields
    )
    assert unprojected == ["WorkerCodeTunnel.tunnelName"]
    assert unbacked == []


def test_projection_drift_flags_a_struct_tag_no_schema_field_claims() -> None:
    # V07: the other direction — a struct tag left in the projection after the schema field it
    # answered to was removed.
    doctored = _doctored_projection_source(
        _DOCTOR_ANCHOR + '\n\n\tStaleName string `json:"staleName"`'
    )
    unprojected, unbacked = _projection_field_drift(
        _schema_object_fields(build_schema()["$defs"]), _go_struct_fields(doctored)
    )
    assert unbacked == ["WorkerCodeTunnel.staleName"]
    assert unprojected == []


# --- V04 / V05: the byte gate over the TypeScript projection ------------------------------


# Every test below that reads a committed TypeScript directory runs once per consumer, so a
# consumer added to the emitter is covered by construction rather than by remembering to assert it.
_TS_CONSUMERS = pytest.mark.parametrize(
    "committed_dir", default_typescript_output_dirs(), ids=lambda path: path.parent.name
)


def test_the_typescript_consumers_are_the_two_committed_extension_directories() -> None:
    # The other direction from the parametrization above: a consumer DROPPED from the tuple stops
    # being emitted and stops being asserted in one move, leaving a stale committed artifact no
    # test reads. Both halves are one projection — the same bytes in each directory — so this pins
    # which directories that projection owns.
    consumers = [
        path.relative_to(_REPO_ROOT).as_posix() for path in default_typescript_output_dirs()
    ]
    assert consumers == ["vscode-extension/contracts", "vscode-desktop/contracts"]


def test_main_writes_the_declarations_into_every_consumer_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The WRITE path, which no test above can reach: every one of them hands
    # write_typescript_artifacts a directory of its own, so an emitter narrowed to one consumer
    # stays green for as long as both committed copies happen to be correct — and the next model
    # change then reds the mirror on an artifact whose regeneration command no longer writes it.
    # Redirected onto tmpdirs, main() must write the projection into EVERY directory the tuple
    # names. Three of them, so an emitter that writes `[0]` — or any fixed slice — reds on the
    # rest rather than on none.
    consumers = tuple(tmp_path / f"consumer{index}" for index in range(3))
    monkeypatch.setattr(contracts_main, "default_output_dir", lambda: tmp_path / "go")
    monkeypatch.setattr(contracts_main, "default_typescript_output_dirs", lambda: consumers)

    assert main() == 0

    declarations = build_typescript_declarations()
    assert {
        directory.name: _collect_committed_declarations(directory) for directory in consumers
    } == {directory.name: {"contracts.d.ts": declarations} for directory in consumers}


@_TS_CONSUMERS
def test_committed_typescript_declarations_match_a_fresh_emission(
    tmp_path: Path, committed_dir: Path
) -> None:
    # V04/V05: the TypeScript half of the mirror. The committed declarations are byte-identical to
    # a fresh emission, with nothing committed the emitter no longer produces — so a projected
    # model edited without a regen reds in the root pytest run, where the model was edited, rather
    # than on the push. A byte-compare is the whole check here: no third-party generator stands
    # between the renderer and the artifact, so nothing is left for a structural fallback.
    assert committed_dir.is_dir(), f"{committed_dir} is missing.\n{_TS_REGEN_HINT}"
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", write_typescript_artifacts),
        _collect_committed_declarations(committed_dir),
    )
    assert (changed, missing, surplus) == ([], [], []), (
        f"TypeScript contracts drift — differs: {changed}; emitted but not committed: {missing}; "
        f"committed but no longer emitted: {surplus}\n{_TS_REGEN_HINT}"
    )


@_TS_CONSUMERS
def test_emitting_typescript_leaves_the_committed_declarations_untouched(
    tmp_path: Path, committed_dir: Path
) -> None:
    # V05: write_typescript_artifacts honours its output_dir seam, so the mirror can never silently
    # repair the drift it exists to report. Only main() writes to a consumer directory. Compared
    # over the whole committed directory, hand-maintained neighbours included.
    before = _collect_all_files(committed_dir)
    write_typescript_artifacts(tmp_path)
    assert _collect_all_files(committed_dir) == before


def test_absent_committed_typescript_directory_reports_the_declarations_missing(
    tmp_path: Path,
) -> None:
    # V05: no skip guard on this half either — an absent or unreadable committed directory reds
    # with the declarations missing rather than passing over nothing.
    _, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", write_typescript_artifacts),
        _collect_committed_declarations(tmp_path / "absent"),
    )
    assert missing == ["contracts.d.ts"]
    assert surplus == []


@_TS_CONSUMERS
def test_typescript_drift_flags_a_changed_declarations_file(
    tmp_path: Path, committed_dir: Path
) -> None:
    # V05: the everyday shape — a projected model edited without a regen, so the committed
    # declarations no longer match the emission. Per consumer: one stale copy reds on its own,
    # which is what keeps a regen that reached only one directory from passing.
    doctored = _committed_copy(tmp_path / "committed", committed_dir)
    (doctored / "contracts.d.ts").write_bytes(b"export interface Stale {}\n")
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", write_typescript_artifacts),
        _collect_committed_declarations(doctored),
    )
    assert changed == ["contracts.d.ts"]
    assert (missing, surplus) == ([], [])


@_TS_CONSUMERS
def test_typescript_drift_flags_a_declarations_file_the_emitter_no_longer_produces(
    tmp_path: Path, committed_dir: Path
) -> None:
    # V05: the other direction, and what the committed side's glob scoping buys — a stale second
    # declarations file reads as surplus, while the hand-maintained neighbours that share that
    # directory do not.
    doctored = _committed_copy(tmp_path / "committed", committed_dir)
    (doctored / "legacy.d.ts").write_bytes(b"export interface Legacy {}\n")
    (doctored / "tsconfig.json").write_bytes(b"{}\n")
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", write_typescript_artifacts),
        _collect_committed_declarations(doctored),
    )
    assert surplus == ["legacy.d.ts"]
    assert (changed, missing) == ([], [])


@_TS_CONSUMERS
def test_typescript_drift_flags_a_stale_declarations_file_in_a_subdirectory(
    tmp_path: Path, committed_dir: Path
) -> None:
    # V05: the committed side walks recursively, as the emitted side does — a stale declarations
    # file one directory down is surplus too, not invisible.
    doctored = _committed_copy(tmp_path / "committed", committed_dir)
    (doctored / "legacy").mkdir()
    (doctored / "legacy" / "old.d.ts").write_bytes(b"export interface Old {}\n")
    changed, missing, surplus = _artifact_drift(
        _fresh_emission(tmp_path / "emitted", write_typescript_artifacts),
        _collect_committed_declarations(doctored),
    )
    assert surplus == ["legacy/old.d.ts"]
    assert (changed, missing) == ([], [])
