# kubecoder-contracts documentation

Topic-area docs for the shared wire-contract package. This page is a pure fan-out index.

- [conventions.md](conventions.md) — the package's pydantic conventions: the
  `CamelModel` base, field naming and aliasing, optionality/defaults, enums, how the
  three API surfaces map to modules, and the rule that any model change is mirrored in
  `../../KubeCoderSpecs/api/*.md` and every consuming app.

## Maintaining this index

Keep this file a thin fan-out: one bullet per topic doc, no prose that belongs in the
docs themselves. When you add a doc under `docs/`, add a one-line link here. When a doc
is removed, delete its line — no stale links, no tombstones.
