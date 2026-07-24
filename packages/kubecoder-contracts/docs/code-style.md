# Code style

The mechanical style for this package. The *modelling* design (which base, aliasing, enums,
serialization) is in [conventions.md](conventions.md); this doc is the lint config and the
Python/Pydantic idioms.

## Lint, format, types

Lint and format are configured **once at the workspace root** (`pyproject.toml`) and apply to
every member, this package included: ruff `target-version = "py313"`, `line-length = 100`,
lint rules `E / W / F / I / B / C4 / UP`, with `kubecoder_contracts` in isort's
`known-first-party`. Verify from the repo root:

```bash
uv run ruff check .
```

The package requires Python `>= 3.13`. Every module opens with `from __future__ import
annotations`.

## Pydantic v2 and modern typing

- **Pydantic v2 only** (`pydantic>=2,<3`). No v1 compatibility shims.
- **PEP 695 generics** where a model is parameterised — e.g. `class
  ListResponse[T](CamelModel)` (`controller_api.py`).
- **`X | None` unions** throughout; never `Optional[X]`.
- **`enum.StrEnum`** for every string enum (see the enum rule in
  [conventions.md](conventions.md)).
- **Defaults** use `Field(default_factory=...)` for collections and always-present nested
  models, never a mutable literal.

## Validation pattern

Cross-field and format invariants are expressed as a `@model_validator(mode="after")` that
returns `self` and raises `ValueError` with a message **naming the offending element** — see
the RFC-1123 DNS-label checks and the tool/service/port uniqueness rules in `manifest.py`.
Keep validation in the model, not in the callers. The full parse-time rule set the manifest
enforces, and the fail-at-parse principle behind it, is [manifest-validation.md](manifest-validation.md).

## Module docstring convention

Every module opens with a docstring that **cites its mirror spec file and the `Dxxx`
decisions it realizes** (e.g. `environment.py` → `controller-api.md`, D012/D027). This is how
a reader ties a model back to its contract and its rationale; keep the citation accurate when
you edit the module.

## Re-export discipline

Every model is re-exported from `__init__.py` and listed in `__all__`. Add a new model to
both; when a model is removed, delete it from the module, the re-export, and `__all__` — no
re-exports left at an old import path, no tombstones (see the root
[change-discipline](../../../docs/conventions/change-discipline.md)).

## The generated Go package is off-limits

`worker/internal/contracts/` is a **generated** projection of these models, never hand-edited.
A model change in the worker closure is propagated by regenerating it, not by editing the Go —
see [go-codegen.md](go-codegen.md).
