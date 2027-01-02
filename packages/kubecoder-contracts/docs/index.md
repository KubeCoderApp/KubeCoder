# kubecoder-contracts documentation

Design and conventions for the shared wire-contract package. This page is a pure fan-out: one line
per doc — read the entry for the area you are changing.

## Modelling conventions

- [base-classes.md](base-classes.md) — the two bases (`CamelModel` / `ManifestBase`), the one
  manifest model that reopens its base and why `Problem` is neither, the one rule that decides when a
  field carries an explicit `alias=`, and why nothing is frozen.
- [conventions.md](conventions.md) — how a model declares optionality and defaults, why every
  optional serializes as a present `null` key (D083), the `StrEnum` name-vs-slug rule and the closed
  sets (D084), and the rule that the wire model leads while the projection adapts (D165).
- [shared-rules.md](shared-rules.md) — a rule more than one layer must agree on is exported from
  this package rather than copied into each consumer: the two env-var-name predicates, the
  home-overlay name predicate, the `PortType` → L4 mapping, KubeCoder's port ranges in the pod and the
  visible-name order environments are listed and picked in.

## The surfaces

- [module-map.md](module-map.md) — which module owns which surface, including the non-HTTP
  contracts: the worker ConfigMap, the MCP tooldefs artifact, the SSE forward, the persisted files.
- [changing-a-model.md](changing-a-model.md) — the ripple a model change causes across the markdown
  contract, the three Python importers and the Go worker, and which gates actually prove you found
  every consumer.
- [route-inventory.md](route-inventory.md) — the shared surface-③ route fixture each side checks
  itself against (CN-07), and the drift it does and does not catch.
- [capabilities-inventory.md](capabilities-inventory.md) — the shared fixture that pins the
  `Environment.capabilities` leaf set to this package's model and to what `kc env describe` renders,
  each leaf `rendered` or `omitted` — plus the `composeTime` block on the three the command shows from
  the pod's own env file instead — so a capability cannot vanish from the worker's hand-written
  mirror.

## The repo-owned manifests

- [manifest-validation.md](manifest-validation.md) — `.kubecoder/config.yaml` (`manifest.py`): the
  parse-time rule set (D134), the fail-at-parse principle, the port range that is KubeCoder's own, why the
  landing-path rule and the `homeOverlays` rule deliberately differ, and what needs sources outside the
  manifest and therefore stays in the controller.
- [project-manifest.md](project-manifest.md) — `.kubecoder/project.yaml` (`project.py`, D148): the
  slice of it the project list reads, its two readers, and why it is kept outside the Go closure.

## The generated projections

- [go-codegen.md](go-codegen.md) — the generated Go projection of the worker subset (D067): the
  emitter and its two normalization passes, the emitted artifacts, the CI drift gate with its local
  pytest mirror and the guards riding with it (D133), and what a worker-closure change costs you.
- [typescript-codegen.md](typescript-codegen.md) — the generated TypeScript declarations both VS
  Code extensions' wire types come from (D223): one projection emitted byte-identically into two
  consumers, the twenty-two roots and their closure, direct emission with neither normalization pass,
  presence and nullability as two independent rules, and the gate's two halves (byte-compare and a
  `tsc` per consumer).

## Style and testing

- [code-style.md](code-style.md) — the mechanical style: workspace-root ruff config, Pydantic v2 and
  modern typing, the `@model_validator` pattern, and the cite-your-spec module docstring.
- [testing.md](testing.md) — the four suites that guard the contracts, what `test_contracts.py`
  asserts, and the fixture patterns it uses.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
