"""Deterministic JSON-Schema normalization passes for the worker contracts (D067).

`models_json_schema` over the worker roots emits two idioms `go-jsonschema` cannot
turn into faithful Go (D067 records both, empirically verified):

- nullable fields as ``anyOf: [X, {"type": "null"}]`` with a sibling ``default: null`` —
  fed verbatim the generator emits ``interface{}`` (losing ``*T`` / ``time.Time``);
- ``Problem`` carries ``additionalProperties: true`` (``extra="allow"``) — the generator
  turns that into an untagged ``AdditionalProperties interface{}`` that injects a junk key
  and breaks wire byte-equality.

These passes rewrite the schema into a normalized projection before it is written, so the
committed schema is the true generator input. Both passes are idempotent.
"""

from __future__ import annotations

from typing import Any

# A node is JSON-Schema (a dict); the schema is a tree of dicts/lists/scalars.
Node = dict[str, Any]


def _is_null_branch(branch: Any) -> bool:
    """True when an `anyOf` branch is the bare `{"type": "null"}` Pydantic nullable tail."""
    return isinstance(branch, dict) and branch.get("type") == "null"


def collapse_nullables(node: Any) -> Any:
    """Recursively rewrite ``anyOf: [X, …]`` → ``X`` for the single-non-null-branch case.

    Walks the whole tree depth-first. For every node carrying an ``anyOf``, the branches are
    partitioned into the non-null branches and the ``{"type": "null"}`` Pydantic nullable
    tails. The collapse is total on arity of the non-null partition:

    - exactly one non-null branch → the node is rewritten to that single non-null branch,
      with the node's surviving sibling keys (everything except ``anyOf`` and the now-dead
      ``default: null``) merged in, then recursed — regardless of whether a ``{"type":
      "null"}`` branch was present. This collapses the 2-branch ``anyOf: [X, {"type":
      "null"}]`` nullable idiom and a degenerate single-branch ``anyOf: [X]`` identically.
      Handles both the inline-type branch (``{"type": "string"}``) and the ``$ref`` branch
      (``{"$ref": "#/$defs/WorkerCodeTunnel"}``);
    - any other arity (more than one non-null branch — an untagged union outside the worker
      subset which the generator would silently turn into ``interface{}`` — or zero non-null
      branches, a degenerate all-null ``anyOf``) → raises ``ValueError``. It must fail loudly
      rather than emit a lossy or meaningless type.
    """
    if isinstance(node, list):
        return [collapse_nullables(item) for item in node]
    if not isinstance(node, dict):
        return node

    if "anyOf" in node:
        branches = node["anyOf"]
        non_null = [b for b in branches if not _is_null_branch(b)]
        # The collapse is only defined for exactly one non-null branch. More than one is an
        # untagged union (out of the worker subset, → interface{}); zero is a degenerate
        # all-null anyOf. Either way fail loudly rather than emit a lossy/meaningless type.
        if len(non_null) != 1:
            raise ValueError(
                "cannot collapse anyOf with "
                f"{len(non_null)} non-null branches (expected exactly one; out of the "
                f"worker subset): {branches!r}"
            )
        # Merge the node's siblings (minus anyOf and the dead default:null) onto the single
        # surviving branch, then recurse into the result. Fires whether or not a null branch
        # was present, so anyOf:[X,null] and anyOf:[X] collapse identically.
        merged: Node = {k: v for k, v in node.items() if k not in ("anyOf", "default")}
        if "default" in node and node["default"] is not None:
            merged["default"] = node["default"]
        merged.update(non_null[0])
        return collapse_nullables(merged)

    return {key: collapse_nullables(value) for key, value in node.items()}


def close_problem(defs: Node) -> None:
    """Close the ``Problem`` def: set ``additionalProperties`` to ``False`` in place.

    ``Problem`` is ``extra="allow"`` in Python (RFC 9457 extension members); on the worker
    side those extensions are never emitted, so the generated Go is a closed
    ``{type, title, status, detail}`` struct. Idempotent.
    """
    defs["Problem"]["additionalProperties"] = False
