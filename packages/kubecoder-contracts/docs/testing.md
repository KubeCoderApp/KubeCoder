# Testing

What "covered" means for the contracts package, and where the tests live. A change that
touches serialization, aliasing, the event union, a manifest invariant, or an enum closure
without a corresponding test is incomplete.

## Where the tests live

Three test suites guard the contracts, all wired into the one workspace run (`testpaths`
includes `packages` and `tools/contracts_codegen/tests`; the Go suite runs under `go test`):

- **`tests/test_contracts.py`** — the package's own behaviour (this doc's focus).
- **`tools/contracts_codegen/tests/test_contracts_codegen.py`** — the emitter that projects
  the models to Go (see [go-codegen.md](go-codegen.md)).
- **`worker/internal/contracts/contracts_roundtrip_test.go`** — Go wire-fidelity.

Run them with `uv run pytest packages/kubecoder-contracts` (this package) or `uv run pytest`
(the full suite); the Go round-trip runs in CI's contracts drift gate.

## What `test_contracts.py` asserts

- **camelCase ↔ snake_case round-trips** per model: `model_dump(by_alias=True)` produces the
  expected wire shape, and `model_validate(wire)` reconstructs the original — including the
  explicit-alias keys (`loadBalancerIP`, `outputTail`, `sessionId`, `sslOffload`,
  `workingDir`).
- **The `EventEnvelope.data` union** is selected by shape across all three members
  (`Environment`, `EnvironmentDeletedData`, `AgentNotificationData`) and across event types.
- **Present-but-null** (D083): unset optionals serialize as present `null` keys, never
  dropped.
- **`extra="forbid"` rejection** on the closed models (Manifest, WorkerEnvConfig, tool,
  capabilities).
- **Manifest invariants:** mixed bare/selector service forms, RFC-1123 name validation +
  max-length, tool/service/port name uniqueness and cross-namespace collision rules,
  `sslOffload`-only-on-http, `limits.memory` presence, no-secret-ref env.
- **Enum closure / disjointness:** the closed value sets and the deliberate removals/splits
  (e.g. the `github` `ro` removal, `PortType` `other` removed, the setup-vs-readiness step
  enums being distinct sets, `SessionRegistryStatus.was_running` never valid as a live
  `SessionState`), plus exact wire-value assertions for the transient `EventType`s and
  `ProblemType.restart_required` / `ProblemType.secret_catalog_unavailable`, and the full
  closed `ProblemType` value list — the assertion that fails if a slug is renamed or reordered
  rather than added.
- **MCP tool defs:** exactly two tools, no `title` leakage in the derived arg schema, and the
  empty closed object for `clear`.

## Fixtures and patterns

Plain module-level `_sample_*()` factory helpers build representative instances
(`_sample_environment`, `_sample_setup_status`, `_sample_runtime_state`, …);
`pytest.mark.parametrize` sweeps value sets. There is **no conftest and no network**, and the
tests are pure in-memory `validate` / `dump` with **one deliberate exception**: the
`ProblemType` Go-projection assertion reads the committed
`worker/internal/contracts/contracts_gen.go` as text. It reaches outside the package because
that is the only placement where a **skipped codegen regen fails inside this package's own
gate** — `tools/run_tests.py` runs ruff plus `pytest packages/kubecoder-contracts` and nothing
else, so the codegen guards and the Go round-trip that would otherwise catch the drift both run
outside it (see [go-codegen.md](go-codegen.md)). Test cases carry their slice-task tags
(`CN-xx` / `TS-xx`) in comments tying each assertion back to its requirement.

The codegen emitter and Go round-trip suites — what they assert and why byte-fidelity
matters — are documented in [go-codegen.md](go-codegen.md).
