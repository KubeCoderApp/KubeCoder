"""The capabilities drift gate, Python half: the shared fixture
``contracts_fixtures/environment_capabilities.json`` says what the Environment contract's
capabilities block carries and what ``kc env describe`` does with each leaf. Here the fixture is
held against the pydantic model it mirrors, so a leaf added, renamed or removed in
:class:`Capabilities` reds until the fixture states the new leaf's disposition. The worker's Go
suite is the other half: it holds the same fixture against the render.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel

from kubecoder_contracts import Capabilities

# tests/ -> kubecoder-contracts/ -> packages/ -> repo root.
_FIXTURE_PATH = (
    Path(__file__).resolve().parents[3] / "contracts_fixtures" / "environment_capabilities.json"
)

_DISPOSITIONS = {"rendered", "omitted"}


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    """The wire sub-model an annotation resolves to, unwrapping unions (``Model | None``)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        nested = _nested_model(arg)
        if nested is not None:
            return nested
    return None


def _model_leaves(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Dotted wire paths of every scalar leaf under ``model``, sub-models recursed into.

    Paths are camelCase: CamelModel's alias generator is what the worker decodes against.
    """
    leaves: set[str] = set()
    for name, field in model.model_fields.items():
        path = prefix + (field.alias or name)
        nested = _nested_model(field.annotation)
        if nested is None:
            leaves.add(path)
        else:
            leaves |= _model_leaves(nested, path + ".")
    return leaves


def _fixture_leaves() -> list[dict[str, Any]]:
    return json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))["leaves"]


def _wire_document(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The one capabilities document the fixture's samples assemble into."""
    document: dict[str, Any] = {}
    for entry in entries:
        *parents, leaf = entry["wirePath"].split(".")
        node = document
        for parent in parents:
            node = node.setdefault(parent, {})
        node[leaf] = entry["sample"]
    return document


def test_fixture_enumerates_exactly_the_model_leaves() -> None:
    # The fixture's leaf set IS the pydantic model's leaf set — the drift gate itself.
    entries = _fixture_leaves()
    fixture_paths = {entry["wirePath"] for entry in entries}
    model_paths = _model_leaves(Capabilities)
    # Non-empty both sides, and no duplicate path collapsing the fixture into a smaller set:
    # an empty or self-shadowing enumeration would make the equality vacuous.
    assert model_paths, "no leaves derived from the Capabilities model"
    assert fixture_paths, "the capabilities fixture is empty"
    assert len(fixture_paths) == len(entries), "the capabilities fixture repeats a wirePath"
    assert fixture_paths == model_paths, (
        f"capabilities fixture drifted from the model: "
        f"missing {sorted(model_paths - fixture_paths)}, "
        f"stale {sorted(fixture_paths - model_paths)}"
    )


def test_leaf_set_check_reds_on_one_sided_drift() -> None:
    # A simulated drift on either side reds the equality — proving it is not vacuous.
    fixture_paths = {entry["wirePath"] for entry in _fixture_leaves()}
    model_paths = _model_leaves(Capabilities)
    assert fixture_paths != model_paths | {"sshd.hostKeyFingerprint"}
    assert fixture_paths | {"samba.mountPath"} != model_paths


def test_every_leaf_states_a_disposition() -> None:
    # Rendered leaves say where they land, omitted ones say why they do not — the
    # halves the worker's render gate reads. Both dispositions occur, so neither side is vacuous.
    entries = _fixture_leaves()
    for entry in entries:
        path = entry["wirePath"]
        assert entry["disposition"] in _DISPOSITIONS, f"{path}: unknown disposition"
        if entry["disposition"] == "rendered":
            describe = entry["describe"]
            for key in ("json", "textLabel", "textFragment"):
                assert describe[key], f"{path}: empty describe.{key}"
        else:
            assert entry["reason"].strip(), f"{path}: omitted without a reason"
    dispositions = {entry["disposition"] for entry in entries}
    assert dispositions == _DISPOSITIONS, f"the fixture records only {dispositions}"


def test_samples_assemble_into_a_valid_capabilities_document() -> None:
    # Every leaf's sample is wire-valid and survives a round trip unchanged, so the
    # document the worker's gate drives through the decode is the contract's own shape. `extra`
    # is forbidden on CamelModel, so a path the model does not carry reds here too.
    document = _wire_document(_fixture_leaves())
    round_tripped = Capabilities.model_validate(document).model_dump(by_alias=True, mode="json")
    assert round_tripped == document
