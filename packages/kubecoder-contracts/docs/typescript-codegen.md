# The TypeScript projection

The two VS Code extensions read the same wire shapes the controller and the worker exchange, so
their TypeScript types are **generated**, never hand-written — a hand-maintained copy would be a
second definition free to drift silently. `contracts.d.ts` is that projection: committed output,
drift-gated, written by the same `tools/contracts_codegen` run that emits the Go artifacts
([go-codegen.md](go-codegen.md)). Never hand-edit it.

**One projection, two consumers.** `default_typescript_output_dirs()` names
`vscode-extension/contracts/` and `vscode-desktop/contracts/`, and `main()` writes the same bytes
into each — the two committed artifacts are byte-identical by construction. There is no
per-consumer projection and no second root tuple: a shape either extension needs is a root of
`TS_ROOT_MODELS`, and the other one carrying it too is expected.

## What it covers

The projection has **its own** root tuple, `TS_ROOT_MODELS` — twenty-two roots — deliberately not the
worker's `ROOT_MODELS`, because most of surface ① is controller-side and outside the worker subset.
The in-pod extension's own needs are a small part of it (`SessionListResponse`, `SessionView`,
`Problem`, `WorkerEnvConfig`, `Environment`); the desktop extension is what carries the
controller-side half — the envelopes the list routes answer in (the fleet's own
`EnvironmentListResponse`, which also names what the controller could not project, and the generic
`ListResponse[T]` the repo routes use), the fleet stream's `EnvironmentGone` and
`EnvironmentSessions`, `CapacityView`, `TunnelStatus`, the create/rename/session-start request
bodies, `SessionOpResult`, `SessionCwdsResponse`, the three enrollment shapes, and the timer
channel's `Timer` and `TimerGone`.

The file is the full transitive closure of those roots, unpruned: 64 defs today, 51 interfaces and
13 enum unions, `Environment`'s controller-side companions (`EnvIssue`, `Capabilities`, `Storage`,
…) included. Pruning it to the members either extension happens to read is deliberately not done —
the rest costs file size and stays correct by construction. `ProblemType` is not in it: that enum is
a Go-side merge, unreachable from the models because `Problem.type` is typed `str`, so
`Problem.type` projects as `string`.

`ListResponse[T]` is rooted **per element type**, so the two routes that answer it type as
`ListResponse_RepoItem_` and `ListResponse_ScoredRepoItem_`. Pydantic mangles the parameterized name
and the renderer takes def keys verbatim; it is deliberately not special-cased for cosmetics. The
fleet route escapes the mangling by not being generic at all — `EnvironmentListResponse` is a model
of its own, because its envelope carries a second field.

## Direct emission, and the two axes (D223)

`build_typescript_declarations()` runs `models_json_schema` over the roots in **serialization** mode
with `by_alias=True` — the same view the Go projection is built from, so the two describe one wire
snapshot — and hands the `$defs` map to `render_declarations()` in `typescript.py`. Neither
`normalize.py` pass runs on this path: both are Go fidelity fixes and both are lossy here. There is
no intermediate schema to commit and no third-party generator, so one command is the whole recipe:

```bash
uv run --no-sync python -m tools.contracts_codegen          # from the repo root
```

Each property is decided by two independent rules:

- **Presence comes from the def's `required` set.** A field outside it emits `foo?: T`. That set is
  exactly what the Go worker's `omitempty` may drop: `SessionListResponse` carries no `required` key
  at all, and an empty session list does reach the extension as a bare `{}`
  ([worker/docs/api/localhost-subpath.md](../../../worker/docs/api/localhost-subpath.md)). Declaring
  such a field present would ship a type asserting a presence production does not deliver — the
  silent drift this projection exists to close.
- **Nullability comes from the schema's own null branches.** `anyOf: [X, {null}]` renders as
  `X | null`, which TypeScript carries natively — and is why `collapse_nullables`, whose whole job is
  erasing that branch for Go, must not run here.

The cost is accepted rather than hidden: a field the controller always emits still types optional
when the model does not require it (`Environment` and `WorkerEnvConfig` are dumped with no
`exclude_none`), so a consumer narrows it.

The rest follows the schema. Enums are literal string unions, `date-time` values are `string`,
docstrings become JSDoc blocks with `*/` escaped, and `Problem` — the one `extra="allow"` model in
the closure — projects to an `[key: string]: unknown` index signature where `close_problem` would
have closed it for Go. Defs are emitted in name order and properties in field-declaration order, so
re-emission over an unchanged tree is byte-identical, which is what the drift gate rests on.

A def shape, field type or `$ref` the renderer does not recognize **raises**: a contracts change this
projection cannot carry reds the emitter instead of shipping a type that lies. The one `unknown` it
emits is the open-model index signature — which is also where a mapping-shaped model would land if
one ever entered the closure, rather than on the raise.

## The gate, in two halves

- **Drift.** `tools/contracts_codegen/tests/test_contracts_drift_mirror.py` re-emits into a tmpdir
  and **byte-compares** against the committed file, reporting changed / missing / surplus. A
  byte-compare is the whole check: no third-party generator stands between the renderer and the
  artifact, so nothing is left for the field-correspondence fallback the Go half needs. The committed
  side is read through a `*.d.ts` glob, so a declarations file the emitter no longer produces reads
  as surplus while the hand-maintained `tsconfig.json` beside it does not.

  **Every consumer is enumerated, and so is the write path.** The mirror's TypeScript half is
  parametrized over the output tuple, so a further consumer is covered by construction, and one test
  pins the tuple itself so a consumer dropped from it cannot leave a stale artifact nobody reads.
  Reading the committed directories is not enough on its own — an emitter narrowed to one consumer
  would stay green — so a second test drives `main()` against a three-entry tuple of tmpdirs and
  asserts every one of them was written.
- **Compile.** `npm run typecheck` in **each** extension is `tsc --noEmit` over its own
  `contracts/tsconfig.json`, which names `contracts.d.ts` alone, sets `strict: true` and carries no
  emit settings. `types: []` is load-bearing: without it tsc auto-loads every `@types` package in
  `node_modules`, and `@types/vscode` does not compile against the default lib this check leaves
  unset. The two runs are not redundant: each proves the artifact stands alone in that subproject's
  own dependency tree. Emission is Python writing text and needs no `node_modules`, which is why
  proving the artifact compiles is a separate step rather than part of generating it.

Where each half runs — CI and the local `kc project` mirror — is
[ci-gates.md](../../../docs/operations/ci-gates.md).

A model entering or leaving the closure costs one step beyond the regen: `EXPECTED_TS_DEFS` in
`tools/contracts_codegen/tests/test_contracts_typescript.py` names every def the projection declares,
and moves in the same commit.

## Where the artifacts live

`vscode-extension/contracts/` and `vscode-desktop/contracts/` — in each case outside that
extension's own sources, so a subproject's layout is free to change without moving its artifact.
Both extensions import the declarations by `import type` at their wire boundaries
([vscode-extension/docs/typing.md](../../../vscode-extension/docs/typing.md),
[vscode-desktop/docs/conventions.md](../../../vscode-desktop/docs/conventions.md)), which erases,
and each `.vscodeignore` excludes `contracts/**`: neither the declarations nor the tsconfig reach
either packaged vsix
([vscode-extension/docs/packaging.md](../../../vscode-extension/docs/packaging.md),
[vscode-desktop/docs/packaging.md](../../../vscode-desktop/docs/packaging.md)).
