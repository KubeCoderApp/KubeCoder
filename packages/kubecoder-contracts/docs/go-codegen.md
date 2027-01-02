# The Go projection and the drift gate

The worker is Go, but the wire contracts are Pydantic. A subset of these models is
**code-generated into Go** (`worker/internal/contracts/`) so the worker speaks the same shapes
without a second hand-maintained source of truth. The Go is a **normalized projection** —
parse-compatible, not byte-identical (D067) — and it is output, never hand-edited. The constraint you
hit while editing a model: a change inside the worker closure is not done until the projection is
regenerated and committed, or the drift gate fails — its local mirror in the root pytest suite first,
CI's stage after.

## How the projection is built

The emitter lives at the repo root (`tools/contracts_codegen/`), not in this package, because its
output lands outside it — here in `worker/`, and for the second projection in each of the two VS
Code extensions ([typescript-codegen.md](typescript-codegen.md)) — and its gate is in the root
`Jenkinsfile`.

1. The worker subset is a fixed list of **root models** (`ROOT_MODELS`). `build_schema()` runs
   `models_json_schema` over them in serialization mode with `by_alias=True`, then merges
   `ProblemType` in by hand — it is otherwise unreachable, because `Problem.type` is typed `str` —
   keeping only its `enum` and `type`.
2. Two **normalization passes** (`normalize.py`) make the schema projectable:
   - `collapse_nullables` rewrites `anyOf: [X, {null}]` → `X`, so an optional becomes a Go `*T` or
     `time.Time` rather than `interface{}`; a degenerate single-branch `anyOf: [X]` collapses the same
     way. It **raises** whenever the branches do not reduce to exactly one non-null member, so a
     genuine untagged union reaching the worker subset fails the build loudly.
   - `close_problem` sets `Problem.additionalProperties = false` so it round-trips as a closed Go
     struct — the `extra="allow"` exception does not cross to Go.
3. The artifacts land in the committed Go package: `contracts.schema.json` (the generator's input),
   `tooldefs.json` and its `tooldefs_gen.go` embed shim, `reservedports_gen.go` with KubeCoder's two port
   ranges ([shared-rules.md](shared-rules.md)), fully-populated golden fixtures under
   `testdata/`, and required-fields-only fixtures under `testdata/minimal/`. All fixtures are
   sorted-key and compact, so a diff is meaningful.

The Go types themselves come from the pinned `atombender/go-jsonschema@v0.22.0`, which the emitter
does not run and does not print — regenerating locally is two commands:

```bash
uv run --no-sync python -m tools.contracts_codegen          # from the repo root; writes every projection
# then, from worker/ (pinned; also in the Jenkinsfile and the emitter's module docstring):
go install github.com/atombender/go-jsonschema@v0.22.0
go-jsonschema --only-models --tags json -p contracts \
    -o internal/contracts/contracts_gen.go internal/contracts/contracts.schema.json
```

## Why a projection, not byte-identity (D067)

Feeding a maintained generator a deterministic, normalized schema is cheaper and safer than a
hand-written emitter: the two passes are the only bespoke logic. Closing `Problem` and accepting
parse-compatibility are safe **because the worker is the producer and the strict Pydantic controller
is the consumer** — the worker never needs to emit extension members. Revisit if a Go controller or
bot ever consumes these types.

## The drift gate

The committed projection is proved against a fresh emission before any image is built: CI's
`Contracts drift gate` stage re-emits, re-runs the pinned generator **to a temp path** and `diff`s
that against `contracts_gen.go`, then holds the package to `gofmt` / `go vet` /
`go test ./internal/contracts/...` (the Go round-trip included). Nothing in the tree is staged or
overwritten, so the diff's exit code is the whole signal. That same temp-path diff is the worker
component's second `test:` step, which is how `kc project test --project worker` reproduces the half
a Python run cannot ([ci-gates.md](../../../docs/operations/ci-gates.md)).

### The local mirror, and where it stops

CI is not the first thing that reds. `tools/contracts_codegen/tests/test_contracts_drift_mirror.py`
re-emits into a tmpdir and compares against the committed directory, inside the root `uv run pytest`
a controller- or bot-scoped agent already runs — so a model edit that was never regenerated fails
where it was made rather than on the push. The same suite mirrors the TypeScript projection
([typescript-codegen.md](typescript-codegen.md)); over this directory it covers two things:

- **Byte-equality over everything `write_artifacts` emits** — the schema, `tooldefs.json` and its
  embed shim, `reservedports_gen.go`, both fixture sets — in both directions, the surplus one being
  the deleted model's leftover fixture.
- **Field correspondence on `contracts_gen.go`**: every field of every object def in the freshly
  emitted schema has a matching Go struct tag and every struct tag answers to a schema field, struct
  names included. Enums project to string constants rather than structs, so they carry no fields and
  stand outside it.

It runs the emitter only, never the pinned generator, so everything past the projection's field names
— types, pointer-ness, `omitempty`, enum value sets, the generated doc comments — and the `gofmt` /
`go vet` / `go test` passes belong to the worker component's own `test:` step and to CI's stage.
Drift confined to those survives a green mirror, which is why every failure it raises quotes **both**
regeneration commands rather than the Python one the reader can run on its own.

Two properties it is built to keep: it emits into a tmpdir and never writes the committed directory,
so it cannot silently repair the drift it reports, and it has no skip guard — an absent committed
directory reds as every artifact missing. The committed side is read through a list of the emitter's
output shapes so the hand-maintained neighbours there (`contracts_gen.go`, which answers to the
structural check and nothing else, and `contracts_roundtrip_test.go`) never read as surplus; the
emitted side is walked unfiltered. Give `write_artifacts` a further output kind and it reads as
*missing* until it is both committed and named in that list.

## The guards riding with the gate (D133)

The other pytests in `tools/contracts_codegen/tests/`, run against the schema and fixtures the
emitter builds rather than against the committed copies the mirror above reads.

- **Fixture coverage (CN-03).** A bijection between the object-typed schema `$defs` (enums excluded)
  and the `FIXTURE_MODELS` keys: it fails if an object def has no full fixture *and* if a fixture maps
  to no object def. This closes the blind spot where a newly-added worker-subset model regenerated
  cleanly yet shipped with zero wire-fidelity coverage — the Go round-trip's both-directions check
  compares the two hand-maintained artifacts to each other, never to the schema, so it cannot catch a
  fixture-less model.
- **Omitempty non-Go-zero default (CN-05).** Every non-required field projects to a Go `omitempty`
  tag, so a Go-emitted zero for a field whose Python default is **non-zero** is dropped from the wire
  and the Pydantic consumer resurrects its default — a silent value inversion. The guard fails if any
  **worker-marshaled** model declares a default that is not Go-zero (`false` / `0` / `""` / `[]` /
  `{}`). The marshaled set is derived **fail-closed** as all object defs minus an explicit
  input/local exemption list — the ConfigMap the worker reads, the request bodies it parses, the
  local `runtime-state.json` it owns — so a newly-added marshaled model is in scope by default.
- **Minimal-projection round-trip (CN-06).** Alongside the populated fixtures the emitter writes a
  required-fields-only projection (`exclude_none` + `exclude_defaults`, so absent optionals and
  empty-default lists are *omitted*, not present-null). It exercises the parse-compatible half of
  D067: an absent optional maps to a Go pointer plus `omitempty` and remarshals byte-stable. That set
  is exempt from the non-zero-fixture guard, since a minimal fixture is legitimately `{}`.

A **fourth** D133 mechanism, the surface-③ route inventory, is deliberately *not* part of this gate:
[route-inventory.md](route-inventory.md).

## The worker-closure rule

Golden fixtures must be **non-zero everywhere** — Go `omitempty` would drop a zero leaf and break the
round-trip's byte-equality — so a worker-closure change costs extra steps:

- **A new worker-subset model** → add it to `ROOT_MODELS`, to the test suite's `EXPECTED_DEFS`, to
  `FIXTURE_MODELS` *and* `MINIMAL_FIXTURE_MODELS`, and add a Go round-trip case. CN-03 fails the build
  if the fixture entries are missing. A model reaching the *TypeScript* closure costs its own step
  ([typescript-codegen.md](typescript-codegen.md)); the two closures are independent.
- **A new enum value reachable from the closure** → give it a non-empty slug containing none of
  `< > &`, which Go HTML-escapes on remarshal. **Know the limit of this check**: the zero-value and
  HTML-character guards inspect *fixture leaf values*, not the schema's enum arrays, so a value that
  never appears in a `FIXTURE_MODELS` instance is verified by nothing. Put it in a fixture.
- **Any field or alias change on a worker-subset model** → regenerate and commit the schema and both
  fixture sets.

The inverse matters too: models and enum values **outside** the closure — most of `controller_api.py`,
including the fleet stream's `EnvironmentGone`, `EnvironmentSessions`, `AgentNotification` and
`PendingClientEnrollment`, the whole client-credential lifecycle, and controller-only `EnvStatus`
values — never touch the gate. Inside it a union is a
build failure, which is why the SSE notification forward and the headless session events are flat.
