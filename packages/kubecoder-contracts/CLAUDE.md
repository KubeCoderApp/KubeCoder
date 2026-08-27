# KubeCoder — Kubecoder-Contracts

The shared **Pydantic v2** wire-contract models — the in-code single source of truth for the
request/response, pushed-frame, manifest and worker-input shapes the apps exchange. It is a library, not a
service. The human-readable companion contracts live in `../KubeCoderSpecs/api/*.md`; this package is
their executable counterpart.

## Environment

- This package lives under `packages/kubecoder-contracts/` in the `/work/KubeCoder` monorepo — a `uv`
  workspace member imported by the `controller/`, `bot/` and `mcp-server/` apps. The root `CLAUDE.md`
  and root `docs/` apply here.
- The Go `worker/` is **not** a workspace member and does not import this package. It consumes a
  generated Go projection of the worker subset, plus one hand-written mirror of `ProjectManifest`.
  The `Environment.capabilities` block it decodes and renders by hand is held to this package's model
  by a shared fixture ([`docs/capabilities-inventory.md`](docs/capabilities-inventory.md)).
- Work scoped to `packages/kubecoder-contracts/`, commit to the single shared repository.

## Specs + docs

Slice artifacts and prior design live in `../KubeCoderSpecs` (the two wire contracts: `api/*.md`;
the cross-cutting REST conventions: `api/README.md`). This subproject's design lives in `docs/`,
indexed by [`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done
until its doc (and, for a decision, the thin `DNNN` index) reflects it.

**Before changing a model, read [`docs/changing-a-model.md`](docs/changing-a-model.md).** Every app
reads these models, so a change ripples: the markdown contract, the re-export lists, the three Python
importers *and their test fixtures*, and the Go worker all move in the same commit. Always the clean
refactor — no optional parameters that preserve old behaviour, no adapter layers, no shims, no
tombstones. The number of files touched is not a cost; an incomplete migration is.

## Testing

Every model change ships with coverage in `tests/test_contracts.py`. A change touching serialization,
aliasing, a model's field set, a manifest invariant or an enum closure without a corresponding test is
incomplete. Patterns and what the suites assert: [`docs/testing.md`](docs/testing.md).

## Verification commands

The Python and the Go half are **separate gates**. The worker is a standalone Go module outside the uv
workspace, so `uv run pytest` never compiles it: the codegen suite reds when the committed Go
projection no longer matches a fresh emission, but past that field-level check a contract change that
breaks a worker call site passes the Python suite green.

```bash
# from the repo root
uv run ruff check .
uv run pytest packages/kubecoder-contracts   # this package only
uv run pytest                                # every Python consumer

# from worker/, whenever the change reaches the worker
# (regenerate + commit the Go projection first — docs/go-codegen.md)
gofmt -l . && go vet ./... && go build ./... && go test ./...
```
