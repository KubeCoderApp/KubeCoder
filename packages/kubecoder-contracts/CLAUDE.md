# KubeCoder — Kubecoder-Contracts

The shared **Pydantic v2** wire-contract models — the in-code single source of truth for the
request/response, pushed-frame, manifest and worker-input shapes the apps exchange. It is a library, not a
service. The human-readable companion contracts live in `../../docs/api/*.md`; this package is
their executable counterpart.

## Environment

- This package lives under `packages/kubecoder-contracts/` in the `/work/KubeCoder` monorepo — a `uv`
  workspace member imported by the `controller/`, `bot/` and `mcp-server/` apps. The root `CLAUDE.md`
  and root `docs/` apply here.
- Two consumers do **not** import this package and read a generated projection of it instead, both
  written by one `tools.contracts_codegen` run. The Go `worker/` is not a workspace member: it
  consumes a generated Go projection of the worker subset ([`docs/go-codegen.md`](docs/go-codegen.md)),
  and reads `.kubecoder/project.yaml` with its own hand-written reader. The
  `Environment.capabilities` block it decodes and renders by hand is held to this package's model
  by a shared fixture
  ([`docs/capabilities-inventory.md`](docs/capabilities-inventory.md)). The two VS Code extensions
  consume a TypeScript projection — `contracts/contracts.d.ts` under each of `vscode-extension/` and
  `vscode-desktop/`, one artifact emitted byte-identically into both, reaching most of surface ①
  (D223, [`docs/typescript-codegen.md`](docs/typescript-codegen.md)).
- Work scoped to `packages/kubecoder-contracts/`, commit to the single shared repository.

## Specs + docs

Slice artifacts and prior design live in `../KubeCoderSpecs`; the two wire contracts and the
cross-cutting REST conventions are `../../docs/api/*.md`. This subproject's design lives in `docs/`,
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

The Python, the Go and the TypeScript halves are **separate gates**. Neither projection's compiler
runs under `uv run pytest`: the codegen suite byte-compares both committed projections against a
fresh emission, but past that a contract change that breaks a worker call site or a `.d.ts` consumer
passes the Python suite green.

```bash
# from the repo root
uv run ruff check .
uv run ruff format --check .
uv run --all-packages pytest packages/kubecoder-contracts   # this package only
uv run --all-packages pytest                                # every Python consumer

# from worker/, whenever the change reaches the worker
# (regenerate + commit the Go projection first — docs/go-codegen.md)
gofmt -l . && go vet ./... && go build ./... && go test ./...

# from the repo root, whenever the change reaches the TypeScript closure
# (regenerate + commit both .d.ts copies first — docs/typescript-codegen.md)
npm --prefix vscode-extension ci && npm --prefix vscode-extension run typecheck
npm --prefix vscode-desktop ci && npm --prefix vscode-desktop run typecheck
```
