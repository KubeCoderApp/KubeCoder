# Changing a model

Every app reads these models, so a change here ripples. The package follows the repo's
[change-discipline](../../../docs/conventions/change-discipline.md) without softening: no optional
parameters that preserve old behaviour, no adapter layers, no shims, no re-exports left at an old
import path. There are no external consumers, so there is never a reason to keep an old wire shape.
The number of files touched is not a cost; an incomplete migration is.

## What one change has to move

A field added, renamed, retyped, or removed lands in the same commit as:

1. **The matching markdown contract** — `../../../docs/api/*.md`. The code and the contract
   are one unit of change; [module-map.md](module-map.md) says which file mirrors which module.
   When a slice splits the ripple across phases — the model moves in one, the behaviour it
   describes lands in another — the contract edit rides the phase that **implements the
   behaviour**, not the one that moves the model. The `docs/api` text states what a caller gets,
   which is only true once the consumer is written; the repo rule and its verification criterion
   are
   [change-discipline.md](../../../docs/conventions/change-discipline.md#where-the-licence-stops).
2. **The re-export lists** — the module, `__init__.py`, and `__all__`. Add to all three, delete from
   all three.
3. **The three Python importers** — `controller/`, `bot/`, `mcp-server/`, including each one's test
   fixtures. A newly **required** field breaks every hand-written camelCase payload across those
   suites, which is usually the bulk of the work.
4. **The Go worker**, if the model is in the worker closure — by regenerating the projection, never
   by editing the Go. See [go-codegen.md](go-codegen.md).
5. **The TypeScript declarations under both extensions**, if the model is in the extension-facing
   closure — same rule, same emitter run, never by editing either `.d.ts`. One emission writes both
   copies, so they move together. The two closures are independent, so a controller-side model can
   be in this one and not the Go one. See [typescript-codegen.md](typescript-codegen.md).
6. **The capabilities inventory**, if the change touches `Capabilities` — that block is outside the
   closure, and its shared fixture states every leaf and what `kc env describe` does with it. A leaf
   added, renamed or removed reds this package's suite until the fixture states it, and the worker's
   until the command carries it. See [capabilities-inventory.md](capabilities-inventory.md).

Adding or removing a **required** field on a controller↔bot model is additionally a *rollout*
concern, not only a code one: those two are separate Deployments and roll independently, so the
change opens a skew window in which the newer half meets a payload shape it rejects. It is sequenced
rather than softened — the window and what bounds it are
[change-discipline.md](../../../docs/conventions/change-discipline.md).

## Removing a model, and adding a tool

Two shapes of change the list above does not describe.

**Removing a model costs a step the emitter will not take for you.** `write_artifacts` writes; it
never deletes. After the regen the retired model's `testdata/<WireName>.json` and its
`testdata/minimal/` twin are still committed, and the drift mirror reports them as *surplus* —
committed artifacts the emitter no longer produces — until they are `git rm`'d. The name also comes
out of every list that enumerates models by hand, each of them the mirror of an add-side step in
[go-codegen.md](go-codegen.md) and [typescript-codegen.md](typescript-codegen.md): `ROOT_MODELS` if
it was a root, the codegen suite's `EXPECTED_DEFS`, `FIXTURE_MODELS` and `MINIMAL_FIXTURE_MODELS`
together with the def and fixture counts asserted beside them, the input/local exemption map if it
was exempt, the Go round-trip's `cases` map, and `EXPECTED_TS_DEFS` if it was in the TypeScript
closure.

**Adding an MCP tool is not a model change.** A tool added to `mcp.py` regenerates `tooldefs.json`
and its `tooldefs_gen.go` embed shim, and nothing else: a tool definition is neither a schema `$def`
nor a field on one, so the committed schema, the fixtures and both `.d.ts` copies are unmoved. Its
argument model is a real model, but the tool's schema derives from it through a `TypeAdapter` rather
than through either projection's roots — what that model may and may not carry is
[module-map.md](module-map.md).

## What actually proves you found them all

Two languages, two gates. Run both.

```bash
# from the repo root — the Python half
uv run ruff check .
uv run ruff format --check .
uv run pytest

# from worker/ — the Go half
gofmt -l . && go vet ./... && go build ./... && go test ./...
```

`uv run pytest` collects `packages`, `controller`, `bot`, `mcp-server` and the codegen tooling's
tests — the last of which reads every committed projection and reds when their artifacts, or the Go
projection's field names, no longer match a fresh emission ([go-codegen.md](go-codegen.md),
[typescript-codegen.md](typescript-codegen.md)). Past that the worker is
invisible to it: **it is not in the uv workspace** — it is a standalone Go module — so nothing
Python-side compiles or runs the Go, and a contract change that breaks a worker call site passes
green. Running only the Python half is the failure mode this section exists to prevent.

When the change touches a model in either projection's closure, regenerate and commit that
projection first; the CI drift gate re-emits and fails on any difference
([ci-gates.md](../../../docs/operations/ci-gates.md)).

`tools/run_tests.py` in this package is the package's own deterministic pass/fail gate. It runs
`ruff check`, `ruff format --check` and `pytest packages/kubecoder-contracts` — **nothing else**,
narrower than either half above, and not sufficient on its own for a change that reaches a consumer.

## The one consumer no gate covers

`ProjectManifest` is outside the Go codegen closure, and the worker reads `project.yaml` with its own
hand-written reader (`worker/internal/projectcli/manifest.go`). No import crosses the boundary, and
the drift gate never looks at it. The model holds only what the controller's project list reads —
each component's key, `description` and `cwd` — and ignores the rest, so a rename or a type change
to one of those three in the Go reader must be made here by hand in the same change; nothing will
tell you if you forget. See [project-manifest.md](project-manifest.md).
