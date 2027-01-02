# Testing

What "covered" means for the contracts package. A change that touches serialization, aliasing, a
model's field set, a manifest invariant, or an enum closure without a corresponding test is
incomplete.

## The suites

Four suites guard the contracts, and they do **not** all run from one command:

- **`tests/test_contracts.py`** — the package's own behaviour. ~275 test functions; this doc's focus.
- **`tests/test_capabilities_fixture.py`** — the Python half of the capabilities inventory: the
  shared fixture's leaf set held against the `Capabilities` model
  ([capabilities-inventory.md](capabilities-inventory.md)).
- **`tools/contracts_codegen/tests/`** — the emitters, their schema guards, and the local mirror of
  the drift gate over both projections ([go-codegen.md](go-codegen.md),
  [typescript-codegen.md](typescript-codegen.md)).
- **`worker/internal/contracts/contracts_roundtrip_test.go`** — Go wire fidelity.

The first three are in the root `testpaths` and run under `uv run pytest`. The last is Go, outside
the uv workspace, and runs under `go test` — see
[changing-a-model.md](changing-a-model.md#what-actually-proves-you-found-them-all).

## What `test_contracts.py` asserts

- **Round-trips per model.** `model_dump(by_alias=True)` produces the expected wire shape and
  `model_validate(wire)` reconstructs the original, including a `mode="json"` hop for the models that
  are also persisted. Alias-bearing keys are pinned literally (`loadBalancerIP`, `sslOffload`,
  `workingDir`, `outputTail`, `sessionId`).
- **Present-but-null (D083).** Unset optionals serialize as present `null` keys. The assertions check
  key *presence* deliberately — a `.get(...) is None` would pass on a dropped key and test nothing.
- **`extra="forbid"` rejection** across the closed models, asserting pydantic's `extra_forbidden`
  error type rather than merely that something raised.
- **The frame payloads' field sets.** `EnvironmentGone` and `AgentNotification` are round-tripped
  camelCase and pinned to *exactly* their fields, because each exists to carry the fact and nothing a
  client already holds — a field added to either is a wire change, not a convenience.
- **Enum closure and disjointness.** Exact wire-value pins for the slugs consumers match on; the
  **full** closed `ProblemType` value list, which fails if a slug is renamed or reordered rather than
  only added; `SessionRegistryStatus.was_running` never validating as a live `SessionState`; and the
  deliberate removals (`GithubLevel.ro`, `PortType.other`).
- **Every manifest invariant** in [manifest-validation.md](manifest-validation.md) — the git-clone
  path derivation and its underivable-url error, the traversal and absolute-path refusals, each
  uniqueness family, the port range, KubeCoder's own ports and the L4-collision rules, the `shmSize`
  and `activationWrapper` grammars, `homeOverlays`, the capability grants' boolean-value refusal, and
  the `env`/`secrets` name rules including a test tying the validator to the exported predicate so the
  two cannot drift apart.
- **The session surfaces**, both kinds: the unified list and its required `SessionMode`, the flat
  `StatusSnapshot`, the headless request bodies, and the SSE `LogEvent` / `MessageEvent` /
  `ResultEvent` payloads.
- **The manifests as wire shapes** — `ProjectManifest` reading each component's `description` and
  `cwd` and ignoring every other key, the leniencies it shares with `kc`'s Go reader (a null
  `projects:` or component is empty), plus the project list and run views.
- **Retirement proofs.** When a field is removed it is asserted *absent from the dump*, *rejected on
  parse*, and gone from `__all__`. This is how the no-tombstones rule is enforced mechanically rather
  than by review.
- **MCP tool defs** — exactly the two tools the worker advertises (`notification` and
  `queue_resume_nudge`), no `title` leaking into either derived argument schema at the root or the
  property level, and `queue_resume_nudge`'s schema pinned argument-less: no properties, no
  `required` key, and no `description` — which is what its arg model's absent docstring buys.

## Fixtures and patterns

Plain module-level `_sample_*()` factory helpers build representative instances
(`_sample_environment`, `_sample_setup_status`, `_sample_runtime_state`, …) and
`pytest.mark.parametrize` sweeps value sets. There is **no conftest and no network** — the imports are
`json`, `datetime`, `pathlib`, `pytest`, `pydantic` and the package itself, and every test is a pure
in-memory `validate` / `dump`.

Most tests carry their slice-task tag in a comment (`TS-`, `CT-`, `CN-`, `SC-`, `EN-`, `PM-`) tying
the assertion back to the requirement that asked for it. Follow it when you add one; a bare assertion
with no traceable requirement is the one that gets deleted by mistake later.

## The tests that read outside the package

Two placements reach outside this package on purpose, both so that a drift the package's own gate
(`tools/run_tests.py` — `ruff check`, `ruff format --check` and
`pytest packages/kubecoder-contracts`, and nothing else) would otherwise miss fails inside it:

- A single test in `test_contracts.py` reads the committed
  `worker/internal/contracts/contracts_gen.go` as text, to assert a `ProblemType` slug reached the Go
  projection. This is the only placement where a **skipped codegen regen** reds in this gate — the
  codegen guards and the Go round-trip that would otherwise catch it both run outside it. No other
  test in that file touches the filesystem.
- `test_capabilities_fixture.py` reads the repo-root `contracts_fixtures/environment_capabilities.json`,
  which is where a capabilities leaf the worker has not caught up with reds
  ([capabilities-inventory.md](capabilities-inventory.md)).
