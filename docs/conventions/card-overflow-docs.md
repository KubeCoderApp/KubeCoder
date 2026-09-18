# Card-overflow handover docs

Tracker issue descriptions are capped so the boards stay scannable — a slice issue ≤ 60 words, a
task ≤ 200 (the limits and the reasoning are in the `kubecoder:youtrack-usage` skill). Most issues
never need more. When one genuinely does — a parked idea carrying design rationale, a blocked item
whose gate needs explaining — the detail goes in a standalone doc under
`../KubeCoderSpecs/handovers/`, and the issue keeps a one-line pointer to it. The depth then lives
versioned and searchable in the specs repo instead of bloating the issue.

`handovers/` is the specs repo's folder for transient docs generally — scratch plans, working notes,
parked analysis. A card-overflow doc is the kind identified by its frontmatter. **A slice's own
artifacts never go here**, live-verification records included: they belong in the slice folder, which
is durable and travels to `slices/completed/`
([slice-test-plan.md](../operations/slice-test-plan.md) §3). The rule below — these docs are deleted
with their issue — is exactly why.

## The doc

An ordinary Markdown file opening with a YAML frontmatter header that links it back to its issue:

```yaml
---
issue: KC-24
status: parked
gate: "blocked until Ubuntu/ZFS upgrade — zfs_bclone_enabled must be 1"
---
```

- `issue` (required) — the issue's readable id. It is the link back to the tracker: the URL is
  derivable from it, so none is written.
- `status` (optional) — the issue's lifecycle state in one word (`parked`, `blocked`, `active`, …),
  so the doc's standing is legible without opening the tracker.
- `gate` (optional) — for a blocked or parked item, the single condition that unblocks it.

Add other scalar fields only when they carry real signal; keep the header a few lines, not a mirror
of the issue. Below the frontmatter, write plain Markdown — the detail the issue cannot hold.

## The pointer in the issue

The issue's description stays within its word limit and ends with a one-line pointer to the doc —
its `handovers/` path — so a reader in the tracker knows the depth exists and where to find it.

## Lifetime

These docs live and die with their issue: they are issue detail parked out-of-line, not an archive.
When the issue is closed, delete its doc. `../KubeCoderSpecs/handovers/` is not where finished
detail accumulates.
