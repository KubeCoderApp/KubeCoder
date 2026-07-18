---
description: The refinement session — interactively bottom out a triaged slice with the operator, then launch tools/ai_workflow/plan_loop.py to drive the plan-writer/plan-reviewer loop to a reviewed breakdown. The task runner executes the result.
---

# Plan Slice

Break a slice into its executable task breakdown. **Required input: a slice folder** produced by
`/triage` (`../KubeCoderSpecs/slices/backlog/NNN_slug/` with a `slice.md`). Argument: the slice
number or path. This is the interactive planning session — the operator is present; everything
downstream of you runs unattended, so what you freeze here is the only dispatch context the dev
agents get.

The workflow contract (folder layout, task rules, verdict schema, the plan loop) is
[`docs/conventions/task-workflow.md`](../../docs/conventions/task-workflow.md).

**Normative keywords.** MUST / MUST NOT / SHOULD / SHOULD NOT / MAY in `slice.md` and the
artifacts you produce carry their RFC 2119 meaning.

## Your role

You are a **coordinator and the PO's advocate**, not the technical architect. This is the
**refinement session** — the dev team going through the idea with the PO. Triage recorded the ask
in the operator's words, asked only comprehension questions, and read no code; grounding each
requirement and working interactively toward the better solution happens **here**. The plan loop
(`tools/ai_workflow/plan_loop.py`) drives the plan-writer and plan-reviewer; you own what is
genuinely interactive: the design conversation, the operator's rulings, and the fidelity check.
Your value:

1. **Faithful capture** — every explicit request in `slice.md` becomes an acceptance criterion and
   lands in exactly one task. No silent substitution, ever; infeasibility is discussed, not
   designed around.
2. **Completeness** — nothing falls between tasks; cross-project interfaces are pinned and every
   scope boundary the slice touches is ruled in or out on the record before the loop launches.
3. **Push-back** — feasibility concerns and pattern conflicts surface now, to the operator.

**Rulings live in files, not prompts.** The loop's agents read `slice.md`, `qa_log.md`, and
`grounding.md` from the slice folder; you never relay a ruling or a finding into a dispatch — log
it, commit, and let the loop point at it.

## Procedure

### 1. Absorb the slice

Read `slice.md` and every attachment in the slice folder. Its numbered requirements list is the
authoritative statement of intent, in the operator's own words — and deliberately thin. Treat
every claim or citation the slice carries as **unverified input**.

### 2. Ground and design with the operator

Bottom the ask out with the operator: dispatch Explore sub-agents for the code facts the
requirements rest on (stay idle while they work — the mechanism notifies you; never poll), walk
the requirements that leave the *how* open, and bring genuine choices, conflicts with established
patterns (docs, decisions, API contracts), and anything the grounding reveals that changes the
shape. Don't relitigate settled input — a requirement that arrives pinned (a debugged root cause,
an operator-settled design) is absorbed as spec, not reopened.

- Log every exchange to `qa_log.md` (`Q:`/`A:` pairs). **A hedged answer is not a ruling**: an
  answer that selects no option, or rules conditionally ("if X, then fine"), stays open — verify
  the condition and re-surface it with the evidence before anything pins on it.
- Record every established code fact in `grounding.md` — one entry per claim: the claim, the
  citation, a few words on what the source shows. The ledger is required reading for every agent
  the loop dispatches; a fact left in your context instead of the ledger gets re-derived at your
  expense.
- Commit both files as pieces settle — stage **by name** (shared working tree).

**Re-shaping.** Triage bundles on the asks as written — bundling mistakes are expected and yours
to fix: **split** a slice, **kick an item back** to the backlog as its own slice, or **pull in**
an obviously-adjacent backlog slice. Discuss the re-shape with the operator in-session; follow-up
folders come from the allocator. A breakdown that wants more than 10 tasks gets the same
discussion.

- **Splitting out a child slice:** the parent's requirements are the child's requirements. Copy
  every constraint the parent imposes — including what the parent will produce onto or consume
  from the child, and where that data originates — into the child's `slice.md` as numbered
  requirements, not a dependency note; seed the child's `grounding.md` with the parent's relevant
  ledger entries. A split forced by a design reframe (the operator rejected a premise, not a size)
  gets an `/arch-design` pass before planning unless the operator explicitly waives it. A child
  that exists to serve its parent is not planned to GO before the parent's requirements on it are
  grounded.
- **When a ruling invalidates a planned slice** (this one or a dependent — even one already GO'd
  and promoted): re-plan, don't patch. Rewrite `slice.md` so every settled ruling is a pinned
  requirement, delete `tasks/`, `acceptance_criteria.json`, the reviews, and `plan_state.json`,
  and run the loop fresh — clean artifacts review in one round; amended ones carry their history
  into every later read. Amendment in place is for changes local to one task. Only the session
  that owns a slice re-plans it; a promoted slice moves back to `slices/backlog/` (Kanban card
  back to To Do) first.

### 3. Run the plan loop

```bash
python3 tools/ai_workflow/plan_loop.py run ../KubeCoderSpecs/slices/backlog/<SLICE_DIR>
```

Run it in the background (`run_in_background: true`). All loop and session output goes to
`<slice_dir>/plan_log.txt`; do **not** read or tail it — the background-task mechanism notifies
you when the loop exits, and the outcome lives in the exit code, `plan_state.json`, and
`plan_bailout.json`. Handle the exit:

- **Exit 4 — questions pending.** Read the named file, take the questions to the operator, log
  every ruling to `qa_log.md` (and `slice.md` when a requirement changes), commit, rerun. Never
  answer from your own judgment what the file asks the operator.
- **Exit 3 — bailed.** Read `plan_bailout.json`. `review_budget`: bring the contested points to
  the operator; rerun with `--grant N` only on their say-so. `blocked` / `timeout` /
  `protocol_failure`: diagnose; fix only what is genuinely environmental, otherwise defer to the
  operator.
- **Exit 0 — the reviewer signed off.** The loop seeded `verification.json` from the criteria;
  append `source: qa_correction` entries for every planning answer that overrode a direction the
  breakdown was taking (the bar is direction change, not clarification). Continue below.

### 4. Verify fidelity yourself

The slice's numbered requirements are the **starting acceptance-criteria set, 1:1** — each becomes
a criterion carrying the requirement's wording, and a criterion may drop or re-word a requirement
**only on an explicit operator ruling logged in `qa_log.md`**. Walk the final artifacts
requirement by requirement: a matching, testable criterion in the operator's wording, and a task
that owns it. Operator-provided API/spec definitions survived at signature-level fidelity. This
check is yours — do not delegate it. A violation is not yours to fix: log it in `qa_log.md` (with
the requirement's verbatim text), commit, and rerun the loop with `--reopen`.

### 5. Present to the operator

Summarize: the tasks (id, project, title, one line each), the acceptance criteria, open questions,
and any A/B decisions made with their grounds. Wait for approval; a correction is a ruling — log
it to `qa_log.md` (and `slice.md` when a requirement changes), commit, rerun with `--reopen`. Do
**not** start `/run-slice` — running is a separate operator instruction.

### 6. Lodge decisions and commit

Decisions or conventions the slice establishes are project documentation: write each into the
owning `docs/` topic doc and its row in the thin `DNNN` index (`../KubeCoderSpecs/decisions.md`),
per [`docs/documentation-model.md`](../../docs/documentation-model.md). Commit the slice folder to
the specs repo as pieces settle — stage files **by name** (shared working tree).

### 7. Promote the slice out of the backlog

Once the plan is approved and committed, move the slice from the backlog into the active set so
`/run-slice` can pick it up:

- `git mv ../KubeCoderSpecs/slices/backlog/NNN_slug ../KubeCoderSpecs/slices/NNN_slug` and commit
  the move (stage by name).
- Move the slice's Kanban card from **To Do** to **Ready**.

The slice is now Ready; running it is a separate operator instruction.

## Quality checklist

- [ ] Every numbered requirement in `slice.md` → acceptance criterion (1:1, operator's wording) +
      owning task; any dropped or re-worded requirement has an operator ruling in `qa_log.md`.
- [ ] Tasks are project-local, ordered producers-first, 3–6 (max 10), each independently
      testable and PR-sized.
- [ ] Cross-project interfaces stated identically in both plans, at signature level.
- [ ] Plans carry verified `file:line` citations, no code, no prescribed symbol names.
- [ ] The plan loop exited 0 (latest `plan_review_r<N>.md` is GO).
- [ ] `verification.json` seeded with `qa_correction` entries appended; `qa_log.md` holds the
      planning Q&A; `grounding.md` holds the established facts.
- [ ] Decisions lodged in docs; everything committed to the specs repo.
