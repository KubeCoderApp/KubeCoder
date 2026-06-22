# Triage

Turn a batch of findings into grounded, sliced implementation work. Argument: path to a findings document (e.g., `tmp/uat_testing.md`).

The findings document can be a UAT run, a list of bugs, a change-request dump, or any unstructured collection of issues. This skill converts it into fully documented implementation slices ready to run.

## What this skill does

You are the orchestrator. You do not write application code — you produce slice documentation that dev agents will execute.

## Procedure

### Phase 1: Collect and consolidate

**1a. Read the findings document** passed as the argument.

**1b. Read the issue tracker.** Fetch the outstanding items in your issue tracker's intake queue. These should be considered alongside the findings.

**1c. Write a consolidated triage document** at `../KubeCoderSpecs/triage_YYYY-MM-DD.md`. Every item gets a numbered entry with:

- Clear description of the issue.
- Source (findings document reference, issue-tracker id, or both).

Group related items. For every item that isn't clear, add a **QUESTION** marker. Present the document to the user and iterate on questions until all items are understood.

### Phase 2: Ground in code

**2a. Research every item.** For each item, find the relevant code. Use `Explore` subagents in parallel batches to investigate groups of related items. For each item, record:

- Exact file paths and line numbers.
- Current implementation state.
- Root cause (for bugs).
- Proposed solution with specific code-level changes.

**2b. Update the triage document** with grounded analysis. Add file references, solution proposals, and follow-up questions where the code doesn't match the reported behavior.

**2c. Present follow-up questions to the user.** Some items will have ambiguities that only live debugging or user clarification can resolve. Iterate until resolved or explicitly deferred to slice implementation.

### Phase 3: Separate non-slice items

**3a. Identify items that don't belong in slices:**

- Infrastructure or tooling quality issues that bypass the dev-agent workflow → extract to a dedicated notes file.
- Already-fixed items → mark as resolved and remove.
- Discussion points without actionable work → flag for user.

**3b. Present the separation to the user** for confirmation before proceeding to slicing.

### Phase 4: Create slices

**4a. Design the slice grouping.** Group items into slices following these principles:

- Each slice should be independently runnable.
- Minimize dependencies between slices (a few are fine).
- Don't make slices too big — 3–6 items per slice is typical.
- Group by area (same screen, same backend service, same subsystem).
- Keep controller-only work separate from bot/worker-only work where it makes sense.

**4b. Write `../KubeCoderSpecs/slice_backlog.json`** with the slice plan:

```json
{
  "created": "YYYY-MM-DD",
  "source": "path/to/findings",
  "slices": [
    {
      "id": "NNN",
      "name": "snake_case_name",
      "title": "Human readable title",
      "items": ["1a", "2b", "3c"],
      "areas": ["controller"],
      "dependencies": [],
      "status": "pending"
    }
  ]
}
```

**4c. Present the slice plan to the user** for review. Adjust groupings based on feedback.

**4d. Create slice directories** under `../KubeCoderSpecs/slices/NNN_name/`. Continue the existing numbering sequence.

### Phase 5: Write slice documentation

For each slice, create the full documentation set. Work through slices in parallel batches using background agents.

**Authoring order matters:**

1. **First pass — overview, acceptance criteria, API contract.** These define what the slice does, what must be true when done, and what API changes are needed. Delegate to subagents in parallel. Each agent creates:
   - `overview.md` — requirements (R1, R2, …), background, dependencies, scope.
   - `acceptance_criteria.json` — structured criteria with IDs (CT-01, WK-01, BT-01, CN-01, RE-01).
   - `api_contract.json` — endpoints and schema changes (or empty if no API changes).

   KubeCoder has no frontend, so slices never need UX design — go straight from acceptance criteria to briefs.

2. **Second pass — briefs.** Write per-subproject briefs that reference the acceptance criteria. Delegate to subagents in parallel.

**Track progress:** Update `slice_backlog.json` status as each slice completes its documentation. Use `docs_complete` when all files are written.

### Phase 6: Update slice index and issue tracker

**6a. Update `../KubeCoderSpecs/README.md`** — add all new slices to the **Pending** section.

**6b. Update the issue tracker.** For each tracker entry that was assigned to a slice:

- Add a slice label (e.g., "Slice 048") — create the label if it doesn't exist.
- Add type labels (Bug, Enhancement, Tech Debt) and area labels.
- Rewrite the entry description with structured markdown (summary, details, action, origin).
- Move the entry from the intake queue to "planned."

### Phase 7: Write summary and DAG

**7a. Create a summary document** at `../KubeCoderSpecs/<triage_name>_summary.md` covering:

- What was done (item count, slice count).
- What the user needs to review (technical designs, architecture decisions).
- Slice overview table (number, title, areas, dependencies, items).
- Removed/deferred items.
- Files created/modified.

**7b. Create a run DAG** at `../KubeCoderSpecs/<triage_name>_dag.md`. The user keeps this open in a notepad next to the execution run to pick the next slice to dispatch — optimise for clarity, copy-paste friendliness, and "can I glance at this and know what's runnable right now."

The DAG must show:

- **A swim-lane batch table** — the parallel run plan, placed first (it's what the user
  scans to pick the next dispatch). Lay it out as a markdown table: **columns are lanes**
  (independent tracks that advance in parallel) and **rows are batches** (everything in one
  row is dispatched together). Model it on the batching grid in
  `triage_2026-06-19_dag.md`.
  - **A row runs in parallel.** Every cell in a row must be mutually independent — no
    dependency edge between any two slices in the same row. A dependency pushes the
    dependent slice *down* into a later row, never sideways into the same row; the rows are
    therefore the dependency layering and the columns are free of inter-row ordering.
  - **Lanes serialize their single-writer file.** What caps parallel width is usually not
    the dependency arrows but shared single-writer files (e.g. the controller's pod-composer,
    the bot's render). Slices that edit the same single-writer file go in the **same lane**
    and advance one batch at a time; name the file each lane owns.
  - **Balance the columns.** Spread slices across lanes so the lane heights come out roughly
    equal — don't pile one long lane next to near-empty ones. Subject to the single-writer
    constraint, even out the heights so the run tapers smoothly rather than bottlenecking on
    one lane. The number of lanes is your target max parallel width.
  - **Checkbox every cell.** Each slice cell is `[ ] NNN` so the user ticks it off on
    dispatch/complete; deferred slices use `[-]`; empty cells use `—`.
  - Follow the table with a short **Notes** list for cross-lane edges and any pull-forward
    reasoning (why a slice sits earlier or later than its lane order alone would suggest).
- **Every active slice** with a one- or two-line description. Each slice appears exactly once. Every active slice gets a `[ ]` checkbox prefix so the user can tick slices off as they dispatch and complete them. Deferred slices use `[-]` instead.
- **Soft ordering edges** between slices, annotated with the *reason* (e.g., "shares <subproject>/src/hooks/use-foo.ts", "doc should reflect the new prompt framing"). Soft edges are ordering hints that minimize merge churn and rework — not hard gates.
- **Free roots** — slices with no predecessors, dispatchable any time — grouped separately from the ordered chain so the user can grab one at a glance.
- **An ASCII visual** of the DAG. Keep it monospace-clean, no heavy Unicode that renders badly in a plain notepad. Nodes appear once, each with a `[ ]` checkbox. Draw the arrows.
- **Deferred slices** in a separate section so they don't clutter the runnable set but are still visible. Use `[-]` prefix.
- **A cheat sheet** at the bottom: max parallel width, longest path, pure sinks, pure sources. This is what the user scans when deciding how many slices to dispatch at once.

**How to discover the edges:**

1. **File overlap.** For each pair of slices touching the same subproject, list the files each slice will write. Same file → soft edge. Adjacent files in the same area (same directory, same test file, same hook) → soft edge. Read the briefs you just wrote — the grounded file paths are the source of truth.
2. **Logical sequencing.** A slice that produces a fact another slice consumes (a new convention, a new doc, a new disablement) gets an edge. Example: a disablement slice should land before a documentation slice that describes "this is disabled."
3. **Contract changes.** A slice that changes a shared contract (API response shape, error taxonomy, event shape) should land before slices that consume the new contract.

Do NOT invent hard dependencies. Slices are intentionally independent where possible — edges are hints, not gates. If you can't find a good reason for an edge, don't draw one.

**The swim-lane table is a *suggested* batching, not a mandate.** The user's parallel
capacity varies run-to-run, so keep the DAG, free roots, and cheat sheet alongside it — when
capacity differs from the table's width, the user picks from free nodes instead. Balance the
lanes for the common case; the rest of the doc carries the flexibility for the exceptions.

**7c. Notify the user:**

```bash
python3 scripts/send_message.py --title "Triage complete" "N items triaged into M slices. Summary at ../KubeCoderSpecs/..._summary.md. Run DAG at ../KubeCoderSpecs/..._dag.md."
```

## Key principles

- **Ground everything in code.** Don't propose solutions without reading the relevant source files. File paths and line numbers make briefs actionable.
- **Don't write application code.** Your output is documentation that dev agents execute. If the user asks for an ad hoc code change, push back and suggest creating a slice.
- **Iterate with the user.** Ambiguous items need clarification. Ask questions early — don't guess and create a slice based on assumptions.
- **Use subagents for parallel work.** Research and slice documentation creation can both be parallelized. Batch work to keep throughput high.
- **All information must have a home.** When triage is done, the user should be able to delete the triage document and slice backlog — all information lives in the slice documentation and the summary.
