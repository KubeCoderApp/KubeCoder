# KubeCoder — Kubecoder-Contracts

The shared **pydantic v2** wire-contract models for KubeCoder — the in-code single
source of truth for the request/response, event, manifest, and worker-input shapes the
apps exchange. It is a library, not a service: the apps import it as a workspace
dependency. The human-readable companion contracts live in
`../KubeCoderSpecs/api/*.md`; this package is their executable counterpart.

## Sandbox environment

- The monorepo is available at `/work/KubeCoder`.
- This package lives under `packages/kubecoder-contracts/` — a `uv` workspace member
  (`[tool.uv.sources] kubecoder-contracts = { workspace = true }`) depended on by the
  `controller/`, `bot/`, and `mcp-server/` apps.
- Dev agents work scoped to the `packages/kubecoder-contracts/` subdirectory but commit
  to the single shared repository.

## Design philosophy

- **Always do the clean refactor.** Changing a model means updating every consuming app
  (`controller/`, `bot/`, `mcp-server/` — the three Python apps that import this package;
  the Go `worker/` consumes the *generated* projection of the worker subset instead, see
  `docs/go-codegen.md`) **and** the matching markdown contract in
  `../KubeCoderSpecs/api/*.md` in the same change. That includes each app's **test
  fixtures**: a new required field breaks every hand-written wire payload, and the full
  workspace suite is what proves you found them all. Do not add optional parameters that
  default to old behavior, adapter layers, or shims. The number of files changed is not a
  cost; incomplete migrations are.
- **No backwards compatibility.** There are no external consumers — the apps are
  developed and deployed together. There is never a reason to preserve an old wire shape.
- **No tombstones.** When a field or model is removed, delete it completely from the
  module, the `__init__.py` re-exports, and `__all__`. No commented-out fields, no
  `# removed` markers, no re-exports at old import paths.
- Because every app imports these models, a change here **ripples**: keep this package
  and `../KubeCoderSpecs/api/*.md` in lockstep — the code and the markdown contract are
  one unit of change.

## Specs repo

Planning documents (change briefs, plans, plan reviews, code reviews) and the
human-readable API contracts are stored in a separate specs repo at `../KubeCoderSpecs`.
If you need context on a slice, feature, or prior design decision, look there — start
with `../KubeCoderSpecs/api/*.md` for the wire surfaces; the `Dxxx` decisions the models cite are
indexed in `decisions.md`, with their rationale in the project `docs/` (see Documentation).

## Documentation

This package's design + conventions live in **`docs/`** as small, single-topic docs indexed by
**`docs/index.md`** — the entry point a plan's required-reading list is built from, so keep each
doc small and its index line precise. Cross-cutting and system-level design lives in the **root**
[`docs/`](../../docs/index.md), and the [documentation model](../../docs/documentation-model.md) is
how the whole set is organized and kept current. A change that alters the design or a convention
here is not done until its doc — and, for a decision, the thin `DNNN` index — reflects it.

This `CLAUDE.md` intentionally stays lean. It is prepended to every turn and to every
dev-agent subagent dispatched from this subproject, so every line here is paid for many
times over.

## Testing expectations

- Every model change must ship with test coverage. The tests live in
  `tests/test_contracts.py` and assert the load-bearing behaviors: camelCase JSON ↔
  snake_case field round-trips, the `EventEnvelope.data` discriminated union, mixed
  manifest service forms, and the worker-input contract.
- A change that touches serialization, aliasing, or the event union without a
  corresponding test is incomplete.

## Code quality

Before committing, verify (from the repo root `/work/KubeCoder`):

```bash
uv run ruff check .
```

Ruff is configured at the workspace root: `target-version = py313`, `line-length = 100`,
lint rules `E/W/F/I/B/C4/UP`.

Tests:

```bash
uv run pytest packages/kubecoder-contracts   # this package only
uv run pytest                                 # full workspace suite
```

## Decision-making

When deciding how to approach a problem, choose an approach and commit to it. Avoid
revisiting decisions unless you encounter new information that directly contradicts your
reasoning. Do not over-explore the codebase — read what you need for the task at hand.
