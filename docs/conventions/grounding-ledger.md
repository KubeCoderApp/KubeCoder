# The grounding ledger — format, freshness, and the drift checker

The claim→source ledgers the AI workflow runs on: the **slice ledger**
(`<slice>/grounding.md`, born in `/plan-slice`, consumed by every planning pass and every task
dispatch) and the **per-task ledger** (`<task>/grounding.md`, written by the code-writer for
behavior-describing prose). One format, one checker. This doc is normative; the agent contracts
point here instead of restating it.

Design rationale (measured waste this replaces): token-usage 2026-07-24 —
`2026-07-24_grounding-ledger-options.md` (P3+P4+P8).

## Entry format — one line per claim

```markdown
# Grounding — slice NNN

verified: KubeCoder@1a2b3c4d5e6f — 2026-07-24

## <topic section>

- G-001: <the claim, one sentence> — `path/to/file.py:186` — "SYSTEM_PERSISTENT_OVERLAY_DIRS = ["
- G-002: <claim> — `../HelmCharts/values.yaml:204-217` — "toolchains:"
```

- **Exactly one line per entry**: `- G-NNN: claim — ` `` `file:line[-line]` `` ` — "anchor"`.
  No prose paragraphs, no history narration, no provenance notes ("added in pass 2") — the
  artifact-hygiene rule (state the current design as if always true) applies to this file
  explicitly. A nuance that will not fit one line is usually two claims; split it.
- **`G-NNN` ids are stable and never reused.** New entries take the next free number; a deleted
  entry's number stays dead. Plans cite entries as `[G-NNN]` — that reference is what lets the
  checker scope a task's fact set and the prune find dead entries.
- **The anchor quotes the deciding text** — a verbatim, greppable substring of the cited line(s),
  chosen so that if the fact changed the anchor breaks. For a universally quantified claim
  ("exactly four", "never", "only") the anchor MUST be the deciding list or condition itself,
  not a nearby landmark: an "exactly four overlays" entry anchors on the overlay list, so a
  fifth entry breaks the anchor.
- **Paths are relative to this repo's root**; sibling repos via `../HelmCharts/…` etc. One
  citation per entry — a claim resting on two sources is two entries.
- **Sweep entries** record a repo-wide search's methodology and its full result, so the next
  agent spot-checks the method instead of re-walking the tree:
  `- G-014 (sweep): rg "corepack" over /work/KubeCoder /work/DockerImages — exactly 3 hits: a, b, c`.
  The stated method is what makes the universal claim falsifiable; a reviewer stays free to
  distrust and rerun it. The checker does not grep-verify sweep entries (status `UNCHECKED`).
- **The `verified:` stamp** (one line, below the title) records the HEAD sha of each cited repo
  at the last verification pass, `Repo@sha` comma-separated, plus the date. Any agent pass that
  verifies or appends entries (grounder, plan-writer, scoped re-grounding) updates it to the
  sha(s) it verified against. The checker and `--repair` never touch it.

The per-task ledger uses the same one-line entry format (ids `G-NNN` scoped to that file;
`path + symbol` citations are acceptable where a line number would churn).

## grounding_check.py — the deterministic drift checker

`tools/ai_workflow/grounding_check.py <slice_dir> [--task NN] [--repair] [--prune] [--json]`
re-greps every entry's anchor against the working tree and reports, per entry:
`OK` (anchor at the cited line) · `MOVED` (anchor found elsewhere in the file, unambiguously) ·
`MISSING` (anchor no longer in the file) · `GONE` (file deleted) · `UNCHECKED` (sweep entry),
plus `commits_since` the stamp. `--task NN` scopes to the entries `[G-NNN]`-cited by that task's
`plan.md`, and also checks the plan's own `file:line` citations (file exists, line in range,
cited-files-touched count). `--repair` rewrites `MOVED` line numbers in place — mechanical, no
model. `--prune` deletes every entry no `tasks/*/plan.md` cites (run at plan finalization).
A ledger without ids/stamp is reported as `legacy` and skipped — dispatches then carry an
"unverified" line instead of a trust line.

## Tiered drift handling

The checker's outcome routes mechanically; **only tier 3 reaches the operator**:

- **Tier 0 — no drift.** The dispatch carries a deterministic trust line ("verified at `<sha>`,
  anchors hold at HEAD"); the receiving agent re-derives nothing.
- **Tier 1 — MOVED.** `--repair` fixes the line numbers; no model involved.
- **Tier 2 — MISSING/GONE.** A scoped re-grounding pass (`slice-grounder` in worklist mode) gets
  the checker's filtered JSON as its **whole** worklist: confirm, update, or falsify exactly
  those entries — never a fresh full grounding.
- **Tier 3 — a load-bearing claim falsified.** Stop; do not repair plans in-session. The
  re-grounding pass has already corrected the ledger, so the escalation names the falsified
  claims **and the recovery path — normally a fresh `/plan-slice` re-plan** ("re-plan, don't
  patch"), which reads the corrected ledger from its first turn. A fresh session that sees
  target state from the start beats one steering around a mid-session correction; the
  escalation's job is a clean stop and a precise list, not remediation.

Where it runs:

1. **Plan loop** (`plan_loop.py`) — before every writer/reviewer dispatch, script-only:
   `--repair`, then the summary line rides the dispatch (trust line, or the drifted-entry list
   for the pass to absorb — no extra agent step mid-loop).
2. **`/run-slice` preflight** — whole ledger + all plan citations, `--repair`; tier 2 → the
   orchestrator dispatches the scoped re-grounding pass; tier 3 → stop before the runner starts.
3. **Task dispatch** (`task_runner.py`) — `--task NN --repair`; the writer prompt carries the
   trust line or the drifted-entry list, and the post-merge checkpoint consult gets the checker
   summary for the remaining tasks as deterministic input.
