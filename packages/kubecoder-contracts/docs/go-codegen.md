# The Go projection and the drift gate

The worker is written in Go, but the wire contracts are defined here in Pydantic. A subset of
these models is **code-generated into Go** (`worker/internal/contracts/`) so the worker speaks
the same wire shapes without a second hand-maintained source of truth. The Go types are a
**normalized projection** of the Pydantic schema — parse-compatible, not byte-identical
(D067). This package stays the single source of truth; the Go is an output.

This is the constraint you hit while editing a model here: a change to a model in the worker
closure is not done until the Go projection is regenerated and committed, or CI's drift gate
fails.

## How the projection is built

The emitter lives at the repo root (`tools/contracts_codegen/`), not in this package, because
its output lands in `worker/` and its gate is in the root `Jenkinsfile`:

1. The worker subset is a fixed set of **root models** (`ROOT_MODELS` in `__main__.py`).
   `build_schema()` runs `models_json_schema(..., mode="serialization", by_alias=True)` over
   them, then merges `ProblemType` in by hand (it is otherwise unreachable, because
   `Problem.type` is typed `str`).
2. Two **normalization passes** (`normalize.py`) make the schema projectable:
   - `collapse_nullables` rewrites `anyOf: [X, {null}]` → `X`, so an optional becomes a Go
     `*T` / `time.Time` rather than `interface{}`. It **raises** on any other `anyOf` arity —
     so a genuine untagged union that escapes the worker subset fails the build loudly rather
     than projecting to `interface{}`.
   - `close_problem` sets `Problem.additionalProperties = false` so it round-trips as a closed
     Go struct (the `extra="allow"` exception does not cross to Go).
3. The outputs are written into the committed Go package `worker/internal/contracts/`:
   `contracts.schema.json` (the generator input), per-model golden fixtures under `testdata/`
   (sorted-key, compact, fully-populated), `tooldefs.json`, and the `tooldefs_gen.go` embed
   shim. The Go types themselves are produced by the pinned `atombender/go-jsonschema@v0.22.0`.

Local regen:

```bash
uv run --no-sync python -m tools.contracts_codegen
# then the pinned go-jsonschema invocation printed by the tool
```

## Why a projection, not byte-identity (D067)

Keeping the maintained `go-jsonschema` generator fed a deterministic, normalized projection
is cheaper and safer than a hand-written emitter: the two normalization passes are the only
bespoke logic, and the fully-populated golden fixtures plus the CI gate keep the Go from
drifting from the Python. Closing `Problem` and accepting parse-compatibility (rather than
byte-identity) are safe **because the worker is the producer and the strict Pydantic
controller is the consumer** — the worker never needs to emit `Problem` extension members.
Revisit if a Go controller or bot ever consumes these types, or the worker must emit problem
extensions.

## The drift gate

The root `Jenkinsfile`'s "Contracts drift gate" stage runs after validate and before the
image builds. It re-emits via the Python emitter, re-runs the pinned `go-jsonschema`, then:

- `gofmt -l internal/contracts` must be empty,
- `go vet` / `go test ./internal/contracts/...` (which runs the round-trip test) must pass,
- `git add -A -- worker/internal/contracts` then `git diff --cached --exit-code` must be
  clean.

The **staging step is load-bearing**: a plain `git diff` would miss a *new untracked fixture*
the author forgot to commit; staging first catches it.

## The worker-closure rule

Because the golden fixtures must be **non-zero everywhere** (Go `omitempty` would drop a zero
leaf and break the round-trip's byte-equality), changes to a worker-closure model carry extra
steps:

- **A new worker-subset model** → add a golden fixture and a Go round-trip case, or the
  round-trip's both-directions guard fails.
- **A new enum value reachable from the closure** → use a non-trivial, **non-zero,
  non-HTML-bearing** slug; an empty/zero value or one containing `< > &` is rejected by the
  emitter's guards (Go HTML-escapes those on remarshal).
- **Any field/alias change on a worker-subset model** → regenerate and commit the schema +
  fixtures.

The inverse matters too: enum values and models **outside** the worker closure (most of
`controller_api.py`, controller-only `EnvStatus` / `EventType` values) never touch the gate —
which is why the SSE notification forward is modelled flat rather than as a discriminated
union, to keep it projectable and the gate green (see the `notifications.py` note in
[conventions.md](conventions.md)). The worker's own note that `internal/contracts/` is never
hand-edited mirrors this from the consuming side.
