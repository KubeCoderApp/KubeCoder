# Slice doc plan — the doc phase's procedure

KubeCoder's documentation pass. The run loop's **doc phase** executes this doc: once the slice's
phases are reviewed and its close-out report is worked through, and before anything of it is pushed,
the driver dispatches one doc-writer session whose instruction is "read this doc and execute it".
This is the slice's **only** prose-doc writer — the executors were told to write none — so every doc
surface the slice's behavior touches is updated here, once, with the whole shipped behavior in view.

## 1. Inputs

- **The slice's diff** — the dispatch names it on disk, one file per repo
  (`<slice>/doc_phase/<repo>.diff`: a section per merged phase — `git diff --stat` on top, then
  that phase's own diff over its landed range); read hunks by path from the file rather than
  re-running `git diff`. The diff is the work list: docs are written from what actually shipped,
  never from the plan's intent.
- **The plan doc** — its done-records say what settled beyond the plan's text; its
  requirements/rulings section carries the operator's decisions worth lodging. Both ride the
  dispatch as a digest; open the plan itself only where a record points. **That is all
  the doc steering there is, by design**: the plan carries no doc-deliverable content
  (plan-template.md holds the rule), and you derive what to write from the diff and the
  rulings — your own reading of the shipped code, never a pre-written spec.
- **`verification.json`** — the slice's acceptance criteria. They are ruled in the test phase, which
  comes after this one; a criterion often names the behavior a page must describe.

## 2. The pass — one writer, whole-slice view

Walk the diff and collect every affected doc surface, then update them all in a single pass; the
indexes and item 3 come last, in the reconcile over the whole tree before the gates. The surfaces:

1. **The user-facing manual** (`manual/`, D158). The binding rule is
   [operator-manual.md](../conventions/operator-manual.md): a slice that changed user-visible
   behavior — `config.yaml`/`project.yaml` keys, bot controls, `kc` commands, lifecycle
   semantics — updates the manual page that covers it. The manual restates freely; ground every
   behavioral claim in the source before writing it.
2. **The dev docs** (`docs/` at every affected scope — root and per-subproject). The rules are
   [documentation-model.md](../documentation-model.md): small topic docs, one fact stated once,
   the index a pure fan-out. Delete or narrow claims the slice falsified; state the current
   design as if it had always been true — no supersession notices, no change narration.
   - **The deploy repository's pages** are part of this surface: its `docs/`, from its
     `docs/index.md`, and its `README.md`. They say what tells the two stages apart, how a change
     reaches each and what goes wrong there, the order for a new `controllerConfig` key, the live
     checks, and how a slice works in the operator's other repositories. A slice that changed how
     KubeCoder is built, configured or deployed, or what a live check has to do, falsifies them from
     here, in a repository its diff may not touch. What is true of one deployment goes on those
     pages and never on this repo's. `.kubecoder/config.yaml` lists the repository.
   - **HelmCharts' README and pages** are part of it too. `KubeCoderApp/HelmCharts` holds the chart
     that anyone else installs KubeCoder from. Its pages are its `README.md`, what other pages it gets,
     and the comments in the chart's values files, which explain each setting. A slice that changed
     what the chart installs or what a setting does falsifies them from here. **The repository is
     public, and what is pushed there can't be taken back**: nothing in it, a commit message included,
     names a deployment or a private repository.
   - **HelmCharts' install steps are not.** `install/README.md` there is the text that the trial on the
     test VM runs ([slice-test-plan.md](slice-test-plan.md) §3), so a phase writes it. A claim on it
     that the diff falsified is a finding for your verdict, not silent repair work.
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
6. **The wire contracts** (`docs/api/*.md`) are verified, never owned here: the
   implementing phase carries a contract correction in the same change as the code
   ([change-discipline.md](../conventions/change-discipline.md)). Where the diff touched a wire
   surface — a route, a payload, a status code, a deciding condition — read the contract section
   that states it and check it still holds. A claim the diff falsified is a finding for your
   verdict, not silent repair work: the correction was owed to a phase, and the gap must surface.
7. **Doc-comments in the diff's own files.** A module comment, a docstring, a test's comment, a
   Jenkinsfile comment, a `CLAUDE.md` line that the diff falsified in a file the slice touched
   is this pass's work, the same as that scope's pages — these are the doc-comment surfaces the
   components' gates cover (§ 3).

## 3. Gates

Run what the changes touch:

- `kc project test --project manual` — the `mkdocs build --strict` gate; a broken anchor or
  nav entry fails it.
- The affected components' gates where doc-comment surfaces or doc-adjacent code changed.
- No gate reads the deploy repository's pages. Resolve each link on a page you changed there by hand,
  and after renaming or removing a page here, those that point at it from there.
- After an edit in HelmCharts, `kc project test` from its root.
- After an edit there or in this repository, the scan that stands before each one's push, over your own
  commits, by the command in [slice-test-plan.md](slice-test-plan.md) §2 step 4. A hit in a commit of
  yours you take out by amending that commit, since a later one that undoes it leaves it a hit.

Mechanical suite breakage goes to the `dev:test-fixer` sub-agent; anything non-mechanical is a
`question`/`blocked` hand-back, never a workaround.

## 4. Landing it — the driver's job, not yours

The phase lands in **one pass**: write everything, gate, commit on the dispatch's doc branch
(specs-repo edits staged **by name**; an edit in the deploy repository or in HelmCharts on the `main`
it has checked out, its commit named in your verdict) — late finds are more commits on the branch
before your hand-back, never a reason to land twice. **Never push — any repo, any branch.** After
your hand-back the driver fast-forwards `main` to the branch, locally, and gates what the run
committed since its full test run, the docs among it. The docs go out with the rest of the slice, in
the push that the test phase makes ([slice-test-plan.md](slice-test-plan.md)): they have no push and
no dev roll of their own. The manual image (`kubecoder-manual`) reaches dev's `/help/` with that
roll, and prd's only through `KubeCoder/Promote-PRD`.
