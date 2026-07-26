# Card-overflow handover docs

Trello card descriptions are capped so the boards stay scannable — Kanban ≤ 60 words, Triage ≤ 200
(the limits and the reasoning are in the shared-host `~/.claude/CLAUDE.md`). Most cards never need
more. When one genuinely does — a parked idea carrying design rationale, a blocked item whose gate
needs explaining — the detail goes in a standalone doc under `../KubeCoderSpecs/handovers/`, and
the card keeps a one-line pointer to it. The depth then lives versioned and searchable in the specs
repo instead of bloating the card.

`handovers/` is the specs repo's folder for transient docs generally — scratch plans, working notes,
parked analysis. A card-overflow doc is the kind identified by its frontmatter. **A slice's own
artifacts never go here**, live-verification records included: they belong in the slice folder, which
is durable and travels to `slices/completed/`
([slice-test-plan.md](../operations/slice-test-plan.md) §3). The rule below — these docs are deleted
with their card — is exactly why.

## The doc

An ordinary Markdown file opening with a YAML frontmatter header that links it back to its card:

```yaml
---
trello_card: 24
trello_url: https://trello.com/c/zLohBuvD/24-setup-a-scavenger-job
status: parked
gate: "blocked until Ubuntu/ZFS upgrade — zfs_bclone_enabled must be 1"
---
```

- `trello_card` (required) — the card's short number.
- `trello_url` (required) — the card's full URL; the link a reader follows from the doc back to the
  board.
- `status` (optional) — the card's lifecycle state in one word (`parked`, `blocked`, `active`, …),
  so the doc's standing is legible without opening Trello.
- `gate` (optional) — for a blocked or parked item, the single condition that unblocks it.

Add other scalar fields only when they carry real signal; keep the header a few lines, not a mirror
of the card. Below the frontmatter, write plain Markdown — the detail the card cannot hold.

## The pointer in the card

The card's description stays within its word limit and ends with a one-line pointer to the doc —
its `handovers/` path, or the doc's own link — so a reader on the board knows the depth exists and
where to find it.

## Lifetime

These docs live and die with their card: they are card detail parked out-of-line, not an archive.
When the card is closed or archived, delete its doc. `../KubeCoderSpecs/handovers/` is not where
finished detail accumulates.
