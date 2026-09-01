# Slice doc plan — the doc phase's procedure

KubeCoder's documentation pass. The run loop's **doc phase** executes this doc: after the test
phase completes, the driver dispatches one doc-writer session — the coordinator — whose
instruction is "read this doc and execute it"; it packages the writing into units it dispatches
as `dev:doc-unit` sub-agents and reconciles after them. This is the slice's **only** prose-doc
pass — the executors were told to write none — so every doc surface the slice's behavior touches
is updated here, once, with the whole shipped behavior in view.

## 1. Inputs

- **The slice's diff** — the dispatch names it on disk, one file per repo
  (`<slice>/doc_phase/<repo>.diff`: `git diff --stat` on top, then the diff over
  `<slice-base>..<base branch>`); read hunks by path from the file rather than re-running
  `git diff`. The diff is the work list: docs are written from what actually shipped, never
  from the plan's intent.
- **The plan doc** — its done-records say what settled beyond the plan's text; its
  requirements/rulings section carries the operator's decisions worth lodging. Both ride the
  dispatch as a digest; open the plan itself only where a record points. **That is all
  the doc steering there is, by design**: the plan carries no doc-deliverable content
  (plan-template.md holds the rule), and you derive what to write from the diff and the
  rulings — your own reading of the shipped code, never a pre-written spec.
- **`verification.json`** — checked off by the test phase; a criterion's evidence often names the
  behavior a page must describe.

## 2. The pass — one unit per scope, whole-slice view

Walk the diff and collect every affected doc surface, then package the writing. **A unit is one
documentation scope** as [documentation-model.md](../documentation-model.md) lays them out — the
root `docs/`, each subproject's `docs/` together with its README, and the manual — merged into a
neighbouring unit when a scope has fewer than about three pages to touch. The indexes and item 3
are the coordinator's own, after the units. The surfaces:

1. **The user-facing manual** (`manual/`, D158). The binding rule is
   [operator-manual.md](../conventions/operator-manual.md): a slice that changed user-visible
   behavior — `config.yaml`/`project.yaml` keys, bot controls, `kc` commands, lifecycle
   semantics — updates the manual page that covers it. The manual restates freely; ground every
   behavioral claim in the source before writing it.
2. **The dev docs** (`docs/` at every affected scope — root and per-subproject). The rules are
   [documentation-model.md](../documentation-model.md): small topic docs, one fact stated once,
   the index a pure fan-out. Delete or narrow claims the slice falsified; state the current
   design as if it had always been true — no supersession notices, no change narration.
3. **Decisions.** A decision the slice established (a new invariant, a changed convention) lands
   in the owning topic doc with a `DNNN` anchor and one line in the spec repo's `decisions.md`
   index, per the documentation model. **Allocate the id here, by reading `decisions.md` at
   append time** — never carry in a number the plan or the slice folder names. The spec repo is
   one working tree shared by parallel sessions, so an id read at planning time may already be
   taken; a duplicate `DNNN` is not self-correcting, because the ids are permanent anchors.
4. **Component READMEs** (`<component>/README.md` and README-shaped entry pages inside a
   component). A claim the slice's diff falsified is this pass's work, same as the dev docs —
   don't card what the diff in front of you disproves.
5. **Generated reference surfaces** (contracts projection, CLI reference) are already current —
   the phase gates enforced them. Do not regenerate by hand; a stale one here is a finding for
   your verdict, not silent repair work.
6. **The spec repo's wire contracts** (`api/*.md`) are verified, never owned here: the
   implementing phase carries a contract correction in the same change as the code
   ([change-discipline.md](../conventions/change-discipline.md)). Where the diff touched a wire
   surface — a route, a payload, a status code, a deciding condition — read the contract section
   that states it and check it still holds. A claim the diff falsified is a finding for your
   verdict, not silent repair work: the correction was owed to a phase, and the gap must surface.
7. **Doc-comments in the diff's own files.** A module comment, a docstring, a test's comment, a
   Jenkinsfile comment, a `CLAUDE.md` line that the diff falsified in a file the slice touched
   belongs to the unit whose scope holds the file, the same as that scope's pages — these are the
   doc-comment surfaces the components' gates cover (§ 3).

## 3. Gates

Run what the changes touch:

- `kc project test --project manual` — the `mkdocs build --strict` gate; a broken anchor or
  nav entry fails it.
- The affected components' gates where doc-comment surfaces or doc-adjacent code changed.

Mechanical suite breakage goes to the `dev:test-fixer` sub-agent; anything non-mechanical is a
`question`/`blocked` hand-back, never a workaround.

## 4. Landing it — the driver's job, not yours

The phase lands in **one pass**: write everything, gate, commit on the dispatch's doc branch
(specs-repo edits staged **by name**) — late finds are more commits on the branch before your
hand-back, never a reason to land twice. **Never push — any repo, any branch.** After your
hand-back the driver runs the full `kc project test` sweep (a red sweep comes back to your
session as a nudge), rebases the branch onto `origin/main`, fast-forwards `main` and pushes.
The dev roll that push triggers is deliberately not tracked: the sweep's `mkdocs --strict`
gate already proved the manual builds, and the manual image (`kubecoder-manual`) reaches
`https://kubecoder.home/help/` when the roll lands on its own. That roll is dev's: this phase pushes
the KubeCoder repo, and prd's image moves only through `Deploy-PRD`.
