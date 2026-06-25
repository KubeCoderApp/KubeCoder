# KubeCoder documentation index

Cross-cutting and system-level documentation for KubeCoder as a whole — the components and how they
fit, the wire surfaces, and conventions that span subprojects. Per-subproject design lives under each
subproject's own `docs/` (start at its `index.md`). This file is a pure fan-out: one line per topic
doc. Read the entry for the area you're working in.

- [documentation-model.md](documentation-model.md) — meta: how this documentation set is organized
  and kept current (layout rules, the thin decision index, who maintains it). Skip for normal changes.

## Maintaining this index

Add a one-line entry when a topic doc is added here, and keep it a pure fan-out — descriptions only,
no prose that belongs in the topic files. When a convention changes, update its topic doc, not this
index. The set is built and swept for staleness per the [documentation model](documentation-model.md).
