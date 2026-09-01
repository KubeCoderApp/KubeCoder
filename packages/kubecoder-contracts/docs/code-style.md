# Code style

The mechanical style for this package. The *modelling* design — which base, aliasing, optionality,
enums — is [base-classes.md](base-classes.md) and [conventions.md](conventions.md); this doc is the
lint config and the Python/Pydantic idioms.

## Lint and target

Lint is configured **once at the workspace root** and applies to every member, this package
included: ruff `target-version = "py313"`, `line-length = 100`, lint rules `E / W / F / I / B / C4 /
UP`, with `kubecoder_contracts` in isort's `known-first-party`, and a `[tool.ruff.format]` section at
defaults — `ruff format` owns wrapping and layout (D240). Verify from the repo root:

```bash
uv run ruff check .
uv run ruff format --check .
```

The package requires Python `>= 3.13`, and every module opens with
`from __future__ import annotations`.

## Pydantic v2 and modern typing

- **Pydantic v2 only** (`pydantic>=2,<3`); it is the package's single runtime dependency. No v1
  compatibility shims.
- **PEP 695 generics** where a model is parameterised — `class ListResponse[T](CamelModel)`.
- **`X | None` unions** throughout; never `Optional[X]`.
- **`enum.StrEnum`** for every string enum.
- **`Field(default_factory=...)`** for collections and always-present nested models, never a mutable
  literal.

## Validation pattern

Cross-field and format invariants are a `@model_validator(mode="after")` that returns `self` and
raises `ValueError` with a message **naming the offending element** — see the RFC 1123 label checks
and the uniqueness rules in `manifest.py`. Keep validation in the model, not in the callers.

A `mode="before"` validator is reserved for materializing a value the later rules must see as
effective, not merely as authored: `ExtraRepo._default_path` derives an omitted `path` before field
validation runs, so every downstream rule compares resolved paths. Say so at the validator when you
reach for it — the ordering is the reason it exists.

The full parse-time rule set the manifest enforces, and the fail-at-parse principle behind it, is
[manifest-validation.md](manifest-validation.md).

## Module docstring

Every module opens with a docstring that states what the module is *for* and cites what it answers
to: the markdown contract it mirrors (`KubeCoderSpecs/api/*.md`) when it has one, and the decision
ids it realizes. Not every module has both — the manifests and the MCP tooldefs mirror no wire
contract, and `_base.py` answers to neither. Cite what is real, and keep the citation accurate when
you edit the module.

Decision ids that scope a single field or enum are cited **inline at that field** rather than hoisted
into the docstring, so a reader who changes one line sees the id that governs it.
