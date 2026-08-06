# The residual sweep — Solution Known cards to a run-ready slice

Slice runs shed residuals: small advisory findings the generation bar routes to Trello cards
instead of fixing mid-run (consult trivia, doc drift, test hygiene). Most are real work but far
too small to justify a planning session each — yet fixing them ad hoc would lose every gate the
workflow exists to provide. The sweep is the lane between: `/triage` marks qualifying cards
**Solution Known** by writing their acceptance criteria onto the card, and
`tools/ai_workflow/sweep_slice.py` batches them into a mechanically generated slice that skips
`/plan-slice` and executes through the ordinary run loop, gates intact.

## The mark, and the litmus

A card earns **Solution Known** only if its acceptance criteria can be written from the card text
alone — outcome-level, no code opened. Triage never opens application code, and this litmus is
what makes the lane safe anyway: the cards that qualify were written by the run loop's own
consults, which already did the grounding (file:line, expected behaviour, an "advisory" marker).
If the criteria would need research, the card goes the normal triage → plan route. Categorically
excluded regardless of how known the fix looks: concurrency or timing behaviour, storage-layout
or wire-contract changes, and any card that leaves something open ("investigate", "decide",
"confirm"). The criteria are appended to the card description under an `## Acceptance criteria`
heading — that section is the card's only mark, persisting across triage sessions until a sweep
archives the card; the Solution Known set is confirmed with the operator like every other sort
outcome.

## The generator

`sweep_slice.py` (docstring holds the payload schema) is filesystem + git only — the triage
session keeps the Trello half. From a payload of one item per card (title, target, verbatim card
body, criteria) it allocates a slice number, writes `slices/NNN_<slug>/` with `slice.md` (the
record: every card quoted), `plan.md` (one phase per item, card bodies blockquoted — which is
also what neutralises stray `###`/`Target:` lines for the parser), and `verification.json` (one
item per criterion), validates with `run_loop.py run <dir> --dry-run`, appends the spec README's
**Pending** line, and stages by name — never a commit, never `git add -A` in the shared tree. It
refuses fewer than five distinct cards without `--force` (a sweep amortises the run's fixed
consult/test/doc overhead; small sets accumulate) and refuses a spec repo that is off `main` (a
parallel run may hold the shared tree on its phase branch).

## Why the run loop needs no changes

The driver executes whatever drivable phase queue `plan.md` contains — it checks no provenance
and never reads `slice.md` — so a generated plan is a first-class citizen; `--dry-run` is the
acceptance gate. A mislabelled card has a safety net without new machinery: per-phase review
still runs, and a writer that finds concurrency, storage, or contract work under a
"known" fix bails with a question — the plan's standing ruling says so — pausing the run instead
of shipping unreviewed risk. Consult, test phase, and doc phase run as for any slice.

## Card lifecycle

Criteria onto the card at triage → swept cards archived with a comment naming the slice folder
when the slice files → one Kanban **To Do** card `[NNN] Residual sweep` → `/run-slice`, launched by the
operator like any other slice, closes out through the normal `close_slice.py` path.
