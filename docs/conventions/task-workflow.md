# The task workflow — slices, tasks, and the runner

How a change moves from idea to merged code. Three operator-initiated sessions plus one script:

1. **`/triage`** — turns findings/requests into **slice folders** (numbered, under
   `../KubeCoderSpecs/slices/`), each holding a self-contained `slice.md` change request.
2. **`/plan-slice`** — interactive planning: breaks one slice into ordered, project-local **tasks**
   (plan-writer + plan-reviewer), emits acceptance criteria and verification artifacts.
3. **`/run-slice`** — launches `tools/ai_workflow/task_runner.py` as a background shell and handles
   bail-outs. The **script**, not a session, drives execution.

The design principle: **files are durable, sessions are ephemeral.** No long-lived session drives the
work. The runner is the only resident process; every agent it spawns is a fresh `claude --agent`
session that reads its inputs from the slice folder, does one job, writes its outputs (including a
machine-readable verdict), and exits.

## Escalation ladder

Each level handles what the level below cannot; nothing skips a level.

1. **The runner** counts and enforces: round caps, task order, git mechanics, protocol validity.
   It never judges.
2. **Consult sessions** (fresh Opus, spawned by the runner) judge: is the tester stuck, how to
   proceed at a limit, is a flagged problem real. Triggered only when (a) a bound is hit or (b) an
   agent flags a problem — plus the per-task checkpoint.
3. **The `/run-slice` session** investigates bail-outs: reads `bailout.json` + state, decides or
   defers, optionally authors new tasks (via `/write-task` in a sub-agent), relaunches the runner.
4. **The operator** decides everything above that: scope changes, spec contradictions, pushes.

Agents never work around environmental problems (a broken tool, a failing harness, missing
credentials). They stop and report `blocked` — screaming early is correct behavior.

## Slice folder layout

```
../KubeCoderSpecs/slices/NNN_slug/
  slice.md                   ← /triage: the change request (intent, absorbed sources, Q&A,
                                operator-provided API/spec definitions at signature fidelity)
  acceptance_criteria.json   ← /plan-slice (unchanged schema: id, area, description)
  api_contract.json          ← /plan-slice, when the slice changes wire surfaces
  verification.json          ← /plan-slice seeds; close-out verification fills verdicts
  qa_log.md                  ← /plan-slice: planning Q&A with the operator
  tasks/
    001_slug/                ← ordered by numeric prefix; strictly sequential execution
      task.json              ← metadata (below)
      plan.md                ← plan-writer: the task's implementation plan
      plan_review.md         ← plan-reviewer verdict on the breakdown/plan
      focus_notes.md         ← code-writer → code-tester hints (what to exercise, where to focus)
      test_results_r<N>.md   ← code-tester round-N writeup (non-trivial findings only)
      code_review_r<N>.md    ← code-reviewer round-N review
      *_result.json          ← per-agent verdicts (contract below)
      consult_<N>.{json,md}  ← consult decisions
  state.json                 ← runner-owned execution state (only the runner writes it)
  bailout.json               ← runner, written when it exits with a bail-out
  test_findings.md           ← final-verification findings (bail path)
```

Task artifacts live in the specs repo (shared working tree): commit by staging files **by name**,
never `git add -A`.

## task.json

```json
{
  "id": "001",
  "slug": "controller_api",
  "project": "controller",
  "title": "One-line imperative title",
  "summary": "2-4 sentences: what this task delivers and why it is its own task."
}
```

`project` is exactly one of `controller`, `worker`, `bot`, `contracts`, `vscode-extension`, `root` —
**a task never spans projects.** Cross-project work is consecutive tasks with the interface defined
at planning time (the producing task first). Execution order is the numeric prefix; there is no
dependency graph — the planner orders tasks so that each can assume all lower-numbered tasks are
merged.

## The verdict contract

Every runner-spawned agent MUST end its session by writing the JSON verdict file named in its
dispatch prompt (always inside the task folder). Shape:

```json
{
  "outcome": "<role-specific enum>",
  "summary": "1-3 sentences for the runner log and consults",
  "details": "optional relative path to a writeup in the task folder"
}
```

| Role | Outcomes |
|---|---|
| code-writer | `done` \| `blocked` \| `missing-task` |
| code-tester | `clean` \| `issues` \| `blocked` |
| code-reviewer | `signoff` \| `issues` \| `critical` |
| test-agent | `clean` \| `findings` \| `blocked` |
| consult | one of the actions offered in its prompt |

- `blocked` — an environmental or premise problem the agent must not work around (details required).
- `missing-task` (writer) — the task needs work outside its own project first (e.g. a backend test
  endpoint for a frontend task). Details name what is missing; the runner bails so the orchestrator
  can author the missing task.
- A missing or unparseable verdict file after the session ends is a **protocol failure** — the
  runner treats it as `blocked`.

## The task loop (runner-enforced)

For each task, in order:

1. **Branch.** `git checkout -b task/<slice>-<task-id>` from the clone's `main`.
2. **Write.** Fresh `code-writer` session (task folder + plan). It implements, lints, commits its
   work, writes `focus_notes.md`, then its verdict. The runner auto-commits any leftover working-tree
   changes so the branch is always clean before testing.
3. **Test loop — hard cap 3 rounds.** Fresh `code-tester` (Sonnet) each round, given the task folder
   and `focus_notes.md` as hints only — never the plan. It tests from its own grounding; trivial
   fixes it makes and commits itself (reported only as a count); non-trivial issues go in
   `test_results_r<N>.md` with outcome `issues`, and the **same** writer session is resumed to fix
   them. `clean` exits the loop. A 3rd `issues` round triggers a consult.
4. **Review loop — hard cap 2 rounds.** Fresh `code-reviewer` over the branch diff
   (`merge-base..HEAD`), given the task's requirements but **not** the plan. `signoff` → merge.
   `issues` → the writer session fixes, one fresh tester round re-tests, then review round 2.
   Round 2 without signoff triggers a consult (typically: merge with the findings flagged for the
   operator at slice end, or bail).
5. **Merge.** Fast-forward the task branch into the clone's `main`; delete the branch.
6. **Checkpoint.** Fresh consult reads the slice state and the merged result: `proceed`, `amend`
   (it edits upcoming task folders directly — inserting or adjusting tasks), or `bail`.

Commit discipline makes resets safe: the writer's work is always committed before a tester runs, so
"drop the tester's changes" is a clean `git reset --hard` to the last writer commit.

## Final verification (v1)

After all tasks merge, the runner spawns the **test-agent** (Sonnet) with a handover assembled from
`acceptance_criteria.json`/`verification.json`: run the full suites, report findings. `clean` →
runner exits 0 with a summary. `findings` → `test_findings.md` + bail-out `reason=test_findings`;
the `/run-slice` session turns findings into new task folders (`/write-task`) and relaunches the
runner, which executes them as ordinary tasks. **Cap: 3 verification rounds** (tracked in
`state.json`); a 4th bails to the operator. Live-deploy verification stays in `/run-slice`'s
close-out — it is post-push and operator-gated.

## Consults

A consult is a fresh session (no agent definition, Opus) spawned with a target-made prompt: the
trigger, the relevant verdicts/writeups, pointers into the slice folder, and an explicit action
vocabulary. It writes `consult_<N>.json` (chosen action + reasoning) and may write
`consult_<N>.md` for detail. The runner maps the action to a transition; an action outside the
offered vocabulary is a protocol failure → bail.

Standard vocabularies:

- **Tester limit (3rd `issues`):** `fresh_writer` (restart with a fresh writer, original input,
  told to test its own work) · `fresh_writer_reset` (same, after dropping all tester commits) ·
  `proceed_to_review` · `bail`.
- **Review limit (round 2 not signoff):** `merge_flagged` (merge; findings surface at slice end for
  Trello cards + operator review) · `bail`.
- **Agent flagged `blocked`/protocol failure:** `retry` (once) · `bail`.
- **Checkpoint:** `proceed` · `amend` · `bail`.

## state.json / bailout.json / exit codes

`state.json` is written atomically by the runner only. It records per task: status
(`pending|in_progress|merged|failed`), branch, rounds used, session ids, and an append-style
`history` list (one entry per agent run: ts, role, round, outcome, verdict path). Slice-level:
`phase` (`tasks|final_verification|done|bailed`) and `verification_rounds`.

`bailout.json`: `{"reason": "<enum>", "task": "<id|null>", "details": "...", "consult": "<path|null>"}`.
Reasons: `missing-task`, `blocked`, `tester_limit`, `review_limit`, `test_findings`,
`verification_limit`, `protocol_failure`, `timeout`, `consult_bail`.

Exit codes: `0` slice complete · `3` bailed (`bailout.json` written) · `2` usage/preconditions ·
`1` unexpected error. Resume with `task_runner.py run <slice-dir> --resume`: merged tasks are
skipped, the in-flight task restarts from its last clean point.

## Session mechanics

The runner spawns sessions through the `claude_session.py` machinery (stream-json, PID-namespace
cleanup, timeout handling), with:

- `--agent <role>` for dev agents; consults run bare.
- `cwd` = the task's project directory (dev agents) or the repo root (consults, test-agent) — so a
  dev session loads its project's `CLAUDE.md` and docs.
- `FORCE_PROMPT_CACHING_5M=1` in the environment — ephemeral sessions must not pay the 1-hour
  cache-write premium.
- Models: code-tester and test-agent run `--model sonnet`; everything else inherits the default.
- Timeouts: writer/tester/test-agent 7200s, reviewer 3600s, consults 1800s. A timeout is a bail
  (`reason=timeout`), not a retry — a stuck agent is a problem to surface, not to mask.
