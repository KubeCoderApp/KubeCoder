# The plan loop — one structural write→review round

`tools/ai_workflow/plan_loop.py` is `/plan-slice`'s mechanical half. The interactive
session pins requirements with the operator and seeds `plan.md`'s header; the loop then runs a
fresh **plan-writer** pass to complete the plan and a fresh **plan-reviewer** pass to judge it.
The review is structural, not optional: **GO is refused without a reviewer verdict on file**, and
it is the only place anything checks the plan against `slice.md` — nobody downstream reads
slice.md again. Session mechanics and models are [agent-dispatch.md](agent-dispatch.md); the loop
that executes the result is [run-loop.md](run-loop.md).

One write→review round; when the review finds blocking problems, one fix round and a confirming
delta-scoped review; **contested after that bails to the operator** — the session brings the
disputed points, records the ruling in plan.md's rulings section, and reruns with `--grant N` on
the operator's say-so (never the script's own call). `--reopen` re-enters a completed loop after
post-GO rulings, buying the fix pass its confirming round.

Exits: **0** GO (the reviewer's `go` verdict is on file and the plan parses as a phase queue) ·
**4** questions pending (an agent raised something only the operator can rule on; record the
ruling in plan.md and rerun — the loop resumes where it paused) · **3** bailed
(`plan_bailout.json`: `contested`, `blocked`, `timeout`, `protocol_failure`).

Every pass is a fresh context reading its inputs from the slice folder; rulings reach agents
through plan.md only — dispatch prompts carry pointers, never relayed content. Agents must leave
the slice folder committed (stage by name — the spec repo is a shared working tree); the loop
nudges once, then bails. Round counts persist in `plan_state.json`; a plan that already parses
with phases (a reset re-plan) enters at review.

## The plan doc

`plan.md` is **the one plan** — read by every executor, and by the operator (legibility is a
design goal; the operator's read is the cheapest review pass there is). The concrete skeleton —
heading levels, the `Target:` line, done-record shape, the `verification.json` schema — is
[plan-template.md](plan-template.md); its shape:

- **Header** (seeded by the interactive session): the one-liner; **requirements/rulings** — every
  requirement and operator ruling, in the operator's words; this section is authoritative on
  intent, is preserved verbatim by the writer, and is where `/run-slice` records mid-run
  operator answers.
- **Ordering constraints** and **not-in-scope**.
- **Phases** — `### P<id> — <title>` sections (format details: [run-loop.md](run-loop.md)), each
  opening with its `Target:` line, **self-sufficient by reference**: outcome, the few constraints
  the executor can't figure out, pointers to attachments. Roughly PR-sized and independently
  reviewable; a phase outgrowing that splits, a section outgrowing ~a page overflows into an
  attachment. No testing or doc phases — the loop owns those.
- **Done-records** are appended under each phase's own heading (never a new `###`): what landed,
  what settled beyond the plan's text, what changes for later phases — hard cap ~25 lines,
  settlements not narration. Finds that affect later phases are edited into those phases, where
  their reader will trip over them.

**`attachments/`** — designs only where the executor genuinely cannot derive them, written at the
altitude a smart dev would want handed to them: a functional description of success, never class
names, pseudo-code, or a specced implementation. Read on demand, never inlined.

**`verification.json`** — outcome-level acceptance criteria, complete against slice.md's numbered
requirements 1:1 in the operator's wording, with `file:line` evidence citations where a criterion
rests on a code fact. Coverage-preservation criteria allowed; doc-truth universals banned.
Checked off in the run loop's test phase.

## The reviewer's charter

ACs outcome-level and complete against slice.md; detailed designs correct (load-bearing citations
verified against the code); every phase's `Target:` present and real; phases independently
reviewable and roughly PR-sized; attachments at the altitude above; nothing load-bearing silently
uncertain. Findings describe problems, never corrections. Verdicts: `go` / `issues` /
`questions`.
