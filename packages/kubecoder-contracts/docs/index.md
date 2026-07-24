# kubecoder-contracts documentation

Topic-area docs for the shared wire-contract package. This page is a pure fan-out index.

- [conventions.md](conventions.md) — the package's pydantic conventions: the two base
  classes (`CamelModel` / `ManifestBase`), field naming and aliasing, optionality/defaults,
  the enum wire-value rule, present-but-null serialization (D083), when a validation rule is
  exported for the apps to share rather than kept private, and how the API surfaces and
  non-HTTP contracts map to modules.
- [code-style.md](code-style.md) — the mechanical style: workspace-root ruff config, Pydantic
  v2 + modern typing, the `@model_validator` pattern, the cite-the-spec module docstring, and
  the re-export discipline.
- [testing.md](testing.md) — what "covered" means: the round-trip / union / present-but-null /
  manifest-invariant / enum-closure assertions in `test_contracts.py`, the `_sample_*` fixture
  pattern, and the codegen + Go round-trip suites.
- [go-codegen.md](go-codegen.md) — the Go projection of the worker subset (D067): how the
  emitter + normalization passes work, the CI drift gate, and the worker-closure rule you hit
  when editing a worker-subset model.
- [manifest-validation.md](manifest-validation.md) — the `.kubecoder/config.yaml` (`manifest.py`)
  parse-time validation rule set (D134): what is validated where, the fail-at-parse principle, why
  the filesystem-landing path rule is multi-segment while `homeOverlays` is single-component, and
  the exported `port_type_l4_protocols` mapping.
- [project-manifest.md](project-manifest.md) — the `.kubecoder/project.yaml` build-unit manifest
  (`project.py`, D148): its `projects`/`autopatch` schema, the `config.yaml`↔`project.yaml`
  boundary, and why it is the `kc`-parsed schema of record kept outside the Go-codegen closure.

## Maintaining this index

Keep this file a thin fan-out: one bullet per topic doc, no prose that belongs in the
docs themselves. When you add a doc under `docs/`, add a one-line link here. When a doc
is removed, delete its line — no stale links, no tombstones.
