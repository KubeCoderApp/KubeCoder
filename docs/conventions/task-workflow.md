# The task workflow — slices, tasks, and the runner

How a change moves from idea to merged code. Three operator-initiated sessions plus two scripts:

1. **`/triage`** — turns findings/requests into **slice folders** (numbered, under
   `../KubeCoderSpecs/slices/backlog/`), each holding a self-contained `slice.md` change request.
2. **`/plan-slice`** — interactive design with the operator, then
   `tools/ai_workflow/plan_loop.py` drives the plan-writer/plan-reviewer loop to a reviewed task
   breakdown; the session verifies fidelity, presents, and promotes the slice from
   `slices/backlog/` up into `slices/`.
3. **`/run-slice`** — launches `tools/ai_workflow/task_runner.py` as a background shell and handles
   bail-outs.

The design principle: **files are durable, sessions are ephemeral.** No long-lived session drives
the work — the **scripts**, not sessions, drive it. The runner and the plan loop are the only
resident processes; every agent they spawn is a fresh `claude --agent` session that reads its
inputs from the slice folder, does one job, writes its outputs (including a machine-readable
verdict), and exits. Rulings and findings travel through the slice folder's files, never through
relayed prompt content.

## Escalation ladder

Each level handles what the level below cannot; nothing skips a level.

1. **The scripts** (task runner, plan loop) count and enforce: round caps and budgets, task
   order, git mechanics, protocol validity, and the deterministic test gate (the runner runs
   `<project>/tools/run_tests.py` itself — checking an exit code is counting, not judging). They
   never judge.
2. **Consult sessions** (fresh Opus, spawned by the runner) judge: is the fix loop stuck, how to
   proceed at a limit, is a flagged problem real. Triggered only when (a) a bound is hit or (b) an
   agent flags a problem — plus the per-task checkpoint.
3. **The `/run-slice` session** investigates bail-outs: reads `bailout.json` + state, decides or
   defers, optionally authors new tasks (via `/write-task` in a sub-agent), relaunches the runner.
4. **The operator** decides everything above that: scope changes, spec contradictions, pushes.

Agents never work around environmental problems (a broken tool, a failing harness, missing
credentials). They stop and report `blocked` — screaming early is correct behavior.

## Nested delegation

Every agent — including one a script spawned — can dispatch sub-agents of its own. The working
rule: **delegate the reading, keep the judgment.** Mechanical, independent, per-item work —
verifying a ledger's citations, hunting the evidence for one verification entry, surveying one
axis of a subsystem — fans out to parallel sub-agents that return conclusions; every verdict,
severity call, and write-back stays with the dispatching agent. Sub-agents hand back **receipts
and conclusions, never evidence** — evidence handed upward sits in the caller's context for the
rest of its session. `Explore` is the leaf: it cannot dispatch agents, so it is the terminal
reader of every fan-out tree.

## Slice folder layout

`/triage` writes a new slice to `slices/backlog/NNN_slug/` holding only `slice.md`; `/plan-slice`
adds the planning artifacts below and promotes the folder to `slices/NNN_slug/`.

```
../KubeCoderSpecs/slices/NNN_slug/
  slice.md                   ← /triage: the change request (intent, absorbed sources, Q&A,
                                operator-provided API/spec definitions at signature fidelity)
  qa_log.md                  ← /plan-slice: the operator's rulings, verbatim (Q:/A: pairs)
  grounding.md               ← planning's claim→source ledger: one line per established code
                               fact — stable G-NNN id, citation, deciding-text anchor, verified:
                               stamp (format + drift checker: conventions/grounding-ledger.md);
                               written by slice-grounder, appended by every plan-loop pass and by
                               plan-scribe, read instead of re-derived
  acceptance_criteria.json   ← plan-writer (unchanged schema: id, area, description)
  api_contract.json          ← plan-writer, when the slice changes wire surfaces
  verification.json          ← plan loop seeds from the criteria; close-out fills verdicts
  plan_review_r<N>.md        ← plan-reviewer round-N review (findings labeled by class)
  plan_questions_r<N>.md     ← plan-writer round-N blocking questions (questions exit)
  plan_brief_*.md            ← plan-briefer / slice-grounder: the evidence behind one operator
                               choice; plan-scribe composes the qa_log entry from it
  plan_*_result_r<N>.json    ← plan-writer / plan-reviewer verdicts (contract below)
  plan_state.json            ← plan-loop-owned state (only the plan loop writes it)
  plan_log.txt               ← plan loop + session output
  plan_bailout.json          ← plan loop, written when it exits with a bail-out
  tasks/
    01_slug/                 ← ordered by two-digit prefix; strictly sequential execution
                               (a letter suffix inserts a task: 04a runs between 04 and 05)
      task.json              ← metadata (below)
      plan.md                ← plan-writer: the task's implementation plan
      grounding.md           ← code-writer: claim→source ledger for behavior-describing prose
                               (same one-line format; path + symbol citations are fine; the
                               code-reviewer verifies citations)
      gate_r<N>.log          ← full output of the runner's Nth test-gate run for this task
      test_results_r<N>.md   ← test-fixer round-N escalation writeup (non-trivial failures only)
      code_review_r<N>.md    ← code-reviewer round-N review
      *_result.json          ← per-agent verdicts (contract below)
      consult_<N>.{json,md}  ← consult decisions
  state.json                 ← runner-owned execution state (only the runner writes it)
  log.txt                    ← runner + session output (append; stdout stays quiet unless -v)
  bailout.json               ← runner, written when it exits with a bail-out
  test_findings.md           ← final-verification findings (bail path)
```

Task artifacts live in the specs repo (shared working tree): commit by staging files **by name**,
never `git add -A`.

## task.json

```json
{
  "id": "01",
  "slug": "controller_api",
  "project": "controller",
  "title": "One-line imperative title",
  "summary": "2-4 sentences: what this task delivers and why it is its own task."
}
```

`project` is exactly one of `controller`, `worker`, `bot`, `contracts`, `vscode-extension`, `root` —
**a task never spans projects.** Cross-project work is consecutive tasks with the interface defined
at planning time (the producing task first). Execution order is the two-digit prefix (99 tasks is
plenty, and two digits keeps task ids visually distinct from three-digit slice numbers); there is
no dependency graph — the planner orders tasks so that each can assume all lower-numbered tasks
are merged. A task added mid-run at a specific point gets a letter suffix (`04a_slug` runs between
`04` and `05`) instead of renumbering.

## The verdict contract

Every script-spawned agent MUST end its session by writing the JSON verdict file named in its
dispatch prompt (inside the task folder for the runner's agents, the slice folder for the plan
loop's). Shape:

```json
{
  "outcome": "<role-specific enum>",
  "summary": "1-3 sentences for the runner log and consults",
  "details": "optional relative path to a writeup in the task folder"
}
```

| Role | Outcomes |
|---|---|
| plan-writer | `done` \| `questions` \| `blocked` |
| plan-reviewer | `go` \| `issues` \| `questions` |
| code-writer | `done` \| `blocked` \| `missing-task` |
| test-fixer | `clean` \| `issues` \| `blocked` |
| code-reviewer | `signoff` \| `issues` \| `critical` |
| test-agent | `clean` \| `findings` \| `blocked` |
| consult | one of the actions offered in its prompt |

The plan-reviewer's verdict also carries per-class finding counts
(`material` / `needs_ruling` / `hygiene`).

- `blocked` — an environmental or premise problem the agent must not work around (details required).
- `missing-task` (writer) — the task needs work outside its own project first (e.g. a backend test
  endpoint for a frontend task). Details name what is missing; the runner bails so the orchestrator
  can author the missing task.
- A missing or unparseable verdict file after the session ends gets **one resume-nudge** (the
  script resumes the session, asking it to write the verdict now); still missing after that is a
  **protocol failure** — the runner treats it as `blocked`, the plan loop bails.
- The same one-nudge rule applies to uncommitted changes: a session that ends with a dirty
  worktree (for the plan loop: a dirty slice folder) is resumed once and asked to commit its
  work; still dirty is a bail-out. The scripts never commit an agent's leftovers themselves.

## The plan loop (plan_loop.py)

`/plan-slice`'s mechanical half. The session settles the design with the operator first —
`slice.md` requirements, rulings in `qa_log.md`, established code facts in `grounding.md` — then
launches `plan_loop.py run <slice-dir>`. The loop dispatches **fresh** plan-writer and
plan-reviewer sessions (never resumed; every pass reads the slice folder from disk) until one of
three terminal states:

- **Exit 0 — GO.** The reviewer signed off. Hygiene findings are fixed in **one unreviewed
  pass** (the GO stands; hygiene never buys a re-review), and the loop seeds `verification.json`
  from `acceptance_criteria.json` — one `source: ac` item per criterion, preserving any
  `source: qa_correction` items the session appended.
- **Exit 4 — questions pending.** An agent raised something only the operator can rule on: the
  writer's blocking questions (`plan_questions_r<N>.md`) or a review with `needs-ruling` findings.
  The session takes the named file to the operator, logs every ruling to `qa_log.md` (and
  `slice.md` when a requirement changes), commits, and reruns — the loop resumes at the pass that
  paused. Questions never spend review budget.
- **Exit 3 — bailed** (`plan_bailout.json`; reasons `review_budget`, `blocked`, `timeout`,
  `protocol_failure`). `review_budget` fires when the budget — **4 review rounds** per planning
  cycle, spanning invocations — is spent without a GO; the session brings the contested points to
  the operator and reruns with `--grant N` on their say-so. The loop never extends its own budget.

Before every writer/reviewer dispatch the loop runs `grounding_check.py --repair`
(script-only; [`grounding-ledger.md`](grounding-ledger.md)) and the dispatch carries the resulting
freshness line — a trust line when anchors hold, or the drifted entries for the pass to absorb; no
extra agent step mid-loop. At GO the loop lints the plans' `CT-`/`G-` references against their
definitions — a dangling id re-enters a writer fix pass instead of surviving to the
orchestrator's fidelity check — and then prunes ledger entries no plan cites (`--prune`).

A review round with `material` findings loops internally: fresh writer fix pass → next review
round, scoped to the changes since the last review (the dispatch names the git range) plus the
prior findings' resolutions. After exit 0 the session verifies fidelity and presents to the
operator; a correction at that point is logged as a ruling and re-enters with `--reopen`, which
adds the one review round the confirming pass needs. `plan_state.json` (loop-owned) carries
phase, round counts, budget, and history across invocations; a fresh loop on a folder that
already has a task breakdown (a reset re-plan) enters at review.

## The task loop (runner-enforced)

For each task, in order:

1. **Branch.** `git checkout -b task/<slice>-<task-id>` from the clone's `main`.
2. **Write.** Fresh `code-writer` session (task folder + plan). Its dispatch carries the
   grounding freshness line (the runner runs `grounding_check.py --task NN --repair` at dispatch:
   a trust line, or the drifted entries to treat as unverified). It implements, lints, runs only
   the tests it wrote or touched (full-suite runs belong to the gate; a pre-hand-back full-suite
   signal goes through a sub-agent), commits its work, then writes its verdict. When the task
   produces behavior-describing prose it maintains `grounding.md` — the claim→source ledger the
   reviewer verifies. A writer (or fixer) that leaves uncommitted changes is nudged once to commit
   them, so the branch is always clean before the next stage.
3. **Gate + fix loop — deterministic; fixer rounds hard-capped at 3.** The runner runs the
   project's test gate itself: `<project>/tools/run_tests.py` (exit 0 = green; full output to
   `gate_r<N>.log`). Green spawns nothing and exits to review. Red spawns a fresh `test-fixer`
   (Sonnet) with the gate log — its whole job is making the gate green: mechanical fixes it
   commits itself; non-trivial failures go in `test_results_r<N>.md` with outcome `issues`, and
   a **fresh** writer session fixes them (its inputs — the escalation, `task.json`, `plan.md`, the
   branch diff — are all on disk; resuming the original session made fix rounds cost ~2.2× per
   turn on accumulated context, token-usage baseline 2026-07-20 §2). The gate re-runs after every
   fixer/writer round — a fixer's `clean` is confirmed, never trusted. A 3rd fixer round with the gate still
   red triggers a consult. The fixer never audits the change or fact-checks prose; finding
   issues is the reviewer's job.
4. **Review loop — round 1's fix is automatic; later rounds are consult-funded; backstop cap
   5.** Fresh `code-reviewer` over the branch diff
   (`merge-base..HEAD`), given the full requirements chain — `slice.md` (the authoritative ask),
   `task.json`, `plan.md` (requirement decomposition, pinned cross-task interfaces), acceptance
   criteria, and `grounding.md` (it verifies the writer's citations rather than re-deriving prose
   claims from scratch; an uncited behavioral claim is a finding). It judges **outcomes, not
   approach**: deviating from the plan while meeting the requirements is not a finding; a missed
   planned edge behavior, a broken pinned interface, or a silent substitution against `slice.md`
   is. The reviewer is told the slice spans multiple tasks — only this task's scope is under
   review, and it tags every finding's **impact** — `blocking` (merging harms the product) or
   `advisory` (true, but no product consequence) — besides its severity.
   `signoff` → merge. `issues` in round 1 → a fresh writer session fixes (reading the review, the
   plan, and the earlier rounds' `writeup_r*.md` from the task folder), the gate re-checks (red
   gets one fixer round), then round 2 verifies.
   **From round 2 on — and for any `critical` — an `issues` verdict goes to a funding consult
   before a writer round is spent.** The runner states the funding bar, which rises a step each
   round: round 2 funds only blocking findings; round 3 only Blocker-grade harm (data corruption,
   a broken core flow, a wire-contract falsity a consumer would implement against); round 4+ only
   a `critical` verdict. When the round's fix range touched no production code (tests and docs
   only — deterministic, from the diff), the dispatch says so and the bar applies one step early.
   The consult judges the findings against the stated bar: `fix_round` (spend a writer round; the
   next review verifies it), `merge` (the findings do not clear the bar — merge now, every
   unresolved finding carded for the operator at slice close-out), or `bail`. At the cap the fund
   option is withheld: merge or bail only. Findings never vanish — a merge under open findings
   cards all of them. Rationale: round cost is flat while the measured marginal value of rounds
   decays hard (slice 099 task 03: rounds 1-2 caught real code Majors, rounds 3-6 converged one
   contract paragraph — token-usage 2026-07-20).
   **Rounds 2+ are delta-scoped**: the reviewer verifies the previous round's findings against
   the fix range (`<previously-reviewed HEAD>..HEAD`) and reviews the fix commits for new
   problems, instead of re-reading the whole branch diff it already reviewed. An unchanged HEAD
   (nothing committed since the last round) falls back to a full review.
   **Every round is told the gate is green**, naming the verified commit and its `gate_r<N>.log`,
   so the review does not spend turns re-running the suite and linter step 3 just ran (70% of 184
   recorded reviews did — token-usage 2026-07-20). Targeted runs stay in scope: the gate proves the
   tests pass, never that they are *good*, so probing a suspect test, an uncovered case, or a
   mutation still earns its turn, and vacuous coverage of new behavior stays a Major. The green
   claim is made only when the recorded green commit **is** the commit under review; if HEAD moved
   past it the dispatch says *unverified* rather than passing on a stale pass.
   A funded fix always gets its next review, so no fix ever merges unreviewed; when the consult
   chooses `merge` instead there is no unreviewed fix — only unfixed findings, carded. (This
   dissolves the old cap+grant machinery and its "confirm the fix" round; the worst case is
   unchanged at 5 reviews / 6 writer rounds, the typical case ends rounds earlier.)
5. **Merge.** Fast-forward the task branch into the clone's `main`; delete the branch. **A red
   gate cannot merge**: unless HEAD is the commit the gate last verified green, the gate re-runs
   here, and red bails (`gate_red`). Red can stall a task; it can never ship.
6. **Checkpoint.** Fresh consult reads the slice state, the merged result, and the checker's
   drift summary for the remaining tasks (deterministic input — which cited files the merge
   touched): `proceed`, `amend`
   (it edits upcoming task folders directly — inserting or adjusting tasks), or `bail`. Skipped
   after the slice's final task — there is no remaining breakdown to judge, and all 21 final-task
   checkpoints in the measured corpus chose `proceed`; post-slice gaps belong to final
   verification.

Commit discipline makes resets safe: the writer's work is always committed before a fixer runs, so
"drop the fixer's changes" is a clean `git reset --hard` to the last writer commit.

## Final verification (v1)

After all tasks merge, the runner spawns the **test-agent** (Sonnet) with a handover assembled from
`acceptance_criteria.json`/`verification.json`: run the full suites, report findings. `clean` →
runner exits 0 with a summary. `findings` → `test_findings.md`, then a **consult judges whether the
findings block** (the test-agent is a finder, not a judge): `fix_tasks` → bail-out
`reason=test_findings`, and the `/run-slice` session turns the findings into new task folders
(`/write-task`) and relaunches the runner, which executes them as ordinary tasks;
`proceed_flagged` → the findings are non-blocking (pre-existing, dormant, out-of-scope) — recorded
in `flagged_findings` for the operator (Trello cards at close-out) and the slice completes. **Cap:
3 verification rounds** (tracked in `state.json`); a 4th bails to the operator. Deploy verification
is separate — `/run-slice`'s final close-out step runs the project's slice test plan
([`operations/slice-test-plan.md`](../operations/slice-test-plan.md)).

## Consults

A consult is a fresh session (no agent definition, Opus) spawned with a target-made prompt: the
trigger, the relevant verdicts/writeups, pointers into the slice folder, and an explicit action
vocabulary. It writes `consult_<N>.json` (chosen action + reasoning) and may write
`consult_<N>.md` for detail. The runner maps the action to a transition; an action outside the
offered vocabulary is a protocol failure → bail.

Standard vocabularies:

- **Fix-round limit (3rd fixer round, gate still red):** `fresh_writer` (restart with a fresh
  writer, original input, told to test its own work) · `fresh_writer_reset` (same, after dropping
  all fixer commits) · `proceed_to_review` (carry the red gate to review — it still cannot merge) ·
  `bail`.
- **Review funding (round ≥2 `issues`, any `critical`):** `fix_round` (the findings clear the
  stated bar — spend a writer round) · `merge` (they do not — merge; findings surface at slice end
  for Trello cards + operator review) · `bail`. At the backstop cap (5): `merge` · `bail` only.
- **Agent flagged `blocked`/protocol failure:** `retry` (once) · `bail`.
- **Checkpoint:** `proceed` · `amend` · `bail`. The prompt carries the merge's file stat and
  prescribes **two-tier judgment**: tier 1 from the history summaries, review verdict, and stat;
  tier 2 (reading diffs/code) only where tier 1 leaves genuine uncertainty — above all a merged
  file a remaining task's `plan.md` grounds itself in.
- **Final-verification findings:** `fix_tasks` (blocking — bail so the orchestrator authors fix
  tasks) · `proceed_flagged` (non-blocking — flag for the operator, complete the slice) · `bail`.

## state.json / bailout.json / exit codes

`state.json` is written atomically by the runner only. It records per task: status
(`pending|in_progress|merged|failed`), branch, rounds used, gate runs and the last gate-verified
commit plus its log (`gate_green_commit` / `gate_green_log` — what the reviewer's dispatch cites),
session ids, and an append-style `history` list (one entry per agent run — plus one per
gate run, role `gate` — with ts, role, round, outcome, session id, **transcript path**, duration). The transcript path points at the session's conversation JSONL under
`~/.claude/projects/` (its sub-agents sit next to it under `<session-id>/subagents/`), so any
later session can research exactly what an agent saw and did. Slice-level: `phase`
(`tasks|final_verification|done|bailed`) and `verification_rounds`.

`bailout.json`: `{"reason": "<enum>", "task": "<id|null>", "details": "...", "consult": "<path|null>"}`.
Reasons: `missing-task`, `blocked`, `tester_limit`, `test_findings`, `gate_red`
(a task reached merge with a red test gate), `verification_limit`, `protocol_failure`, `timeout`,
`consult_bail`.

Exit codes: `0` slice complete · `3` bailed (`bailout.json` written) · `2` usage/preconditions ·
`1` unexpected error. Resume with `task_runner.py run <slice-dir> --resume`: merged tasks are
skipped, the in-flight task restarts from its last clean point, and task folders added since the
last run (next free number, or a letter suffix for a specific insertion point) are picked up
automatically — the runner re-scans `tasks/` before every task.

**Crash recovery.** `state.json` tracks the in-flight agent session (`in_flight`: task, role,
session id). When a run dies mid-agent (host restart, quota stop, Ctrl-C), `--resume` reattaches:
the worktree is preserved exactly as the crash left it and the interrupted session is resumed with
a recovery prompt (reassess, finish, commit, write the verdict). Consults are never reattached
(cheap, and their action vocabulary may have changed), and a timed-out session is never reattached
— a stuck agent is a problem to surface, not to continue.

## Session mechanics

The scripts spawn sessions through the `claude_session.py` machinery (stream-json, PID-namespace
cleanup, timeout handling), with:

- All runner and session output written to `<slice>/log.txt` (stdout only under `-v/--verbose`) —
  progress never lands in a calling session's context; outcomes are read from the exit code,
  `state.json`, and `bailout.json`. The log names every spawned session id + transcript path and
  is **committed with the slice artifacts at close-out** — with `state.json` it is the complete
  who-did-what record of the run.

- `--agent <role>` for dev and plan agents; consults run bare.
- `cwd` = the task's project directory (dev agents) or the repo root (consults, test-agent, plan
  agents) — so a dev session loads its project's `CLAUDE.md` and docs.
- `FORCE_PROMPT_CACHING_5M=1` in the environment — ephemeral sessions must not pay the 1-hour
  cache-write premium.
- Models (D177 — graded writer routing): the code-writer's **initial implementation round** runs
  the model selected by `task.json`'s `grade` — `mechanical` → Sonnet, `standard` (or absent) →
  Opus, `gnarly` → Fable; the planner grades at breakdown time (criteria in the plan-writer agent
  definition; doubt resolves to Opus, because an under-graded round 1 predictably burns review
  rounds while an over-grade costs a bounded premium). **Every other writer round, the
  code-reviewer, and consults are pinned to Opus** — a misgraded round 1 is corrected by the
  default model, never compounded — and a fix-round writer after a Sonnet round 1 is told so and
  may redo the implementation instead of patching (a Fable round 1 gets no such note). test-fixer
  and test-agent run Sonnet. Nothing inherits the CLI's saved default model.
- Timeouts: code-writer/test-agent/plan-writer 7200s, fixers/reviewers 3600s, consults 1800s,
  nudges 900s; the gate subprocess 3600s. A timeout is a bail (`reason=timeout`), not a retry —
  a stuck agent is a problem to surface, not to mask.
- **An account session-limit window is not an agent outcome.** A session killed by the API's
  "You've hit your session limit · resets …" message is detected by the runner: it sleeps until
  the stated reset and redispatches the same round fresh — the round is not counted, no consult
  is spawned into the same wall, and `reviewed_head` is not stamped. More generally, a review
  round that produced no review never advances `review_rounds` (measured: one dead round moved
  the funding bar and forced a cold full re-review).
