# Slice test plan — the test phase's procedure

KubeCoder's deploy-verification procedure. The run loop's **test phase** executes this doc. It is
the run's last step, which the loop also calls Acceptance: once a slice's phases are merged and
reviewed and its docs are written, the driver dispatches a session whose instruction is "read this
doc and execute it". That session makes the slice's pushes. The procedure, the gate semantics, and
how findings route live here, not in the dispatch prompt.

**Why a slice validates on `kubecoder@dev`.** The sandbox suites prove the code against faked and
in-process seams; the only place the full controller→worker→bot→cluster stack runs for real is a
live KubeCoder, and `kubecoder@dev` is a full parallel instance with its own env pods that a push
to `main` rolls. **The app never moves on prd under this plan** — it advances only through the
gated `KubeCoder/Promote-PRD` promotion (§5), and a commit this plan pushes to the deploy repository
reaches dev alone, since prd syncs that repository's `prd` branch.

That is not the same as prd being untouched. A slice whose `Target:` list includes the **image
repository** does reach prd: a facility image its push builds — the dev image, a toolchain,
local-home — is composed by digest at the next environment start on both stages (D274), so every prd
env started after the build runs it. §2 step 4 is where that lands, and it is where to think about
it. The environments' Samba is none of these: this repo builds it, and it moves with the app.

**Three repositories beside this one have a part in it**, all checked out with it because
`.kubecoder/config.yaml` lists them under `repos:`:

- **The deploy repository** holds the chart that dev and prd run and each stage's configuration. Its
  `docs/` has the pages on the running instances, and what this plan names there is a path in that
  repository.
- **The image repository** builds the dev image and the toolchain images.
- **HelmCharts**, `KubeCoderApp/HelmCharts`, holds the chart that anyone else installs KubeCoder from,
  and its install page. Neither stage runs that chart. **The repository is public, and what is pushed
  there can't be taken back**, so a scan stands before each push (§2 step 4).

## 1. Coordination — the driver-held devlock, no permission gate

**The driver holds the devlock for the whole of this phase** (D179): the `flock` is taken in the
`run_loop.py` process before the session is dispatched, and released once a round has left nothing
to do — a driver crash releases it via fd close. It is let go too while the run writes what a
finding asks for (§4), and taken again before the next round. Under that hold, **pushing
`origin/main` and rolling `kubecoder@dev` for this slice's verification is pre-authorized — the lock
*is* the coordination; there is no operator ask and no permission gate in this plan.** Parallel
sessions block on the same flock (`scripts/devlock.sh` in the spec repo; `devlock.sh status` names
the holder), so two sessions can never validate on dev at once.

What stays outside the pre-authorization: **promoting the app to prd**, changes to the stored
secrets, and standalone `terraform` runs — operator territory, per the deploy repository's
`docs/operations/deploy-operations.md`. So does a change on a node, which is a card and no part of
the slice. A push of the deploy repository is *inside* the pre-authorization and reaches dev alone.
A push of the image repository is inside it too, even though what it builds reaches prd — the plan
requires that push — so prd exposure there is a question of what the image changes (§2 step 4), never
a permission one. A push of HelmCharts is inside it once the scan has passed it, and never before.

## 2. Fetch, rebase, push, wait for CI

1. **Fetch and rebase onto `origin/main`**, so the image you ship is a superset of what is already
   live on dev — a push from a lagging clone can revert another session's live dev change (the
   deploy repository's `docs/operations/deploy-hazards.md`). Where the rebase conflicts, resolve only
   what is mechanical, such as two sides that touch adjacent lines. A conflict in which both sides
   changed the same behavior is a finding (§4), not yours to resolve: abort the rebase. A branch that
   holds origin's tip already (`git merge-base --is-ancestor origin/main HEAD`) needs no rebase, and
   where it took that in by a merge, a rebase brings the conflicts back that the merge settled.

2. **Contracts changed? Regenerate the projections and commit them first** — the Go artifacts, the
   extension's TypeScript declarations, or both, depending on which closure the change reaches — or
   the CI drift gate rejects the push before any image builds ([ci-gates.md](ci-gates.md)).

3. **Re-validate the rebased tree.** Your dispatch carries the driver's loop-tail gate sweep —
   `kc project lint` + `build` + `test`, per component, commit-stamped: green rows there are
   established fact, not yours to re-run at entry. The rebase voids that: it produced a tree
   nothing has run against, and the next check otherwise is CI — after the push. Re-run
   `kc project lint`, `build` and `test` (the full cross-component sweep including the manual's
   `mkdocs build --strict`) on the rebased tree. **A branch whose gates are red is not pushed**,
   no special cases — mechanical breakage goes to the `dev:test-fixer` sub-agent, anything else
   routes as a finding (§4) without pushing. Rebase-only breaks pushed this way have reached prd
   and taken a fleet app down.

4. **Push — every repo the slice touched, not just this one.** The plan's `Target:` lines name
   any sibling repos (the deploy repository, the image repository, …); push each repo's local commits
   too, using the inline credential helper form in the deploy repository's
   `docs/operations/deploy-operations.md`. A reviewed-but-unpushed sibling commit silently never
   reaches the deploy it was meant for, and a chart commit left behind this way has crash-looped the
   dev controller.

   **The plan's `## Push order` decides, where it has one.** Without one, **push KubeCoder before the
   deploy repository** when the chart commit needs what the new image provides: wait for
   Build-Main's pin commit, rebase the deploy repository's `main` onto `origin/main` — the pin
   commit moved it — and push the chart commit on top. Three things invert that:

   - Removing a config key. The deploy repository's `docs/operations/config-key-rollout.md` has the
     orderings per direction (for a required, no-default key none closes the window on dev; it is
     real and accepted).
   - A new image that refuses to start without an environment variable the chart adds: push the
     deploy repository first, since the running image ignores a variable it does not read.
   - A pin that Build-Main writes for the first time: push the deploy repository first, with the path
     in its stage files, since Build-Main's last stage fails on a path they do not hold.

   Once dev syncs, look at dev's controller pod: a half-landed pair crashloops it with a green build
   over it (the deploy repository's `docs/operations/deploy-hazards.md`).

   **HelmCharts goes last** where the plan has no order of its own: once the build is green and dev runs
   it (step 5), since its push is the one that can't be taken back. Where §3 asks for a trial on the
   test VM, that one has passed first.

   **Scan right before each push of HelmCharts, of the deploy repository and of this repository**, after
   the last fetch. It reads every commit of the range, among them those that you or a rebase made, which
   no scan of the driver's has read. In HelmCharts it looks for secrets and for names that must not be
   public, in this repository for secrets and for a change of the scan itself, and in the deploy
   repository for such a change alone. The deploy repository's
   `scripts/scan-push.py` says how it works. From the root of the repository to be pushed, with both
   paths absolute:

   ```bash
   export DEV_PROJECT_ROOT=<this repository's checkout>
   scan=$(python3 -c 'import os, tomllib; print(tomllib.load(open(os.environ["DEV_PROJECT_ROOT"] + "/.aiworkflowrc", "rb"))["delivery"]["before"][0])')
   sh -c "$scan --answers <slice_dir>/asks origin/main..main"
   ```

   - **Exit `0`** lets that push go out.
   - **Exit `1` is a hit.** Push nothing there, nor in any repository after it in the order, and hand
     back `action`. Its `summary` has each `HIT` line, which says where the hit is and not what it is,
     and that the run is to be resumed. The resumed driver runs the same scan and puts the hit to the
     operator as a question with `Accept it`. Their answer stands in the slice's `asks/`, where
     `--answers` has your next scan read it. Only the operator clears a hit, also one that looks like
     nothing.
   - **Any other exit** means that no scan was made. Push nothing there or after it either, and hand
     back `blocked`.

   **The image repository's push is the one that reaches prd**, per the preamble: prd's running envs
   keep the image they started with, but every prd env started after the build runs the new one.
   Take that exposure knowingly rather than by surprise: once the build lands, a broken image is a
   live prd problem to report, not a dev artefact.

   **The driver checks this behind your round**, over every repo the run recorded as touched
   (`origin/<base>..<base>`, spec repo excluded): a repo left behind comes back to your session
   as a nudge — push what is owed, in whatever order the repos need — and past the second nudge
   the run bails `unpushed` (the dev plugin's `run-delivery.md`). The order is yours to
   choose; the driver never pushes for you.

5. **Wait for the CI build** with `track_build.py` — never hand-poll Jenkins; the command is in the
   deploy repository's `docs/operations/deploy-operations.md`. The green build ends at its pin
   commit, and the tracker follows that commit into Argo's sync of `kubecoder@dev`: its exit `0`,
   with the summary reporting `kubecoder-dev` rolled, is dev running the build, and the live checks
   start there. A red build (exit `1`) or a failed roll (exit `5`, the diagnosis file named in the
   summary) routes per §4 before any live check. Every other stop, and what it asks of you, is in the
   same doc's "A green build is not a rolled dev".

## 3. Live tests on `kubecoder@dev`

With the new build deployed, run the slice's live checks against `kubecoder@dev`: every
verification item the sandbox suites could not prove (live-deploy residuals in
`verification.json`, plus "the original symptom no longer reproduces" for a fix slice). The
access spine — port-forward, bearer token, env-pod naming — is the deploy repository's
`docs/operations/live-verification.md`; read it rather than re-deriving access.

**A slice that changes HelmCharts' chart or its install steps, or what that chart installs by
default, is also tried on the test VM**, beside its checks on dev, which runs the deploy repository's
chart and shows nothing of this one. The deploy repository's `docs/operations/k3s-trial.md` is the
procedure. The trial installs the images of this slice's build, so it comes after the green build, and
before HelmCharts' push (§2 step 4), so that a fault only the VM shows is never public. It takes
HelmCharts as a directory, the checkout with the very commit that is then pushed; a change to that
commit takes another trial. Where the slice has nothing to push there, it installs HelmCharts' `main`
as origin has it.

**Check off `verification.json` as you go**: per item, a verdict with the evidence that earned it.

**The artifacts go in the slice folder**, so the evidence moves to `slices/completed/` with the
slice:

- findings → `<slice_dir>/live_verification_r<n>.md`
- the check-off → `verification.json` itself (committed, staged by name)

`<n>` is the test round, starting at 1 and incrementing each time §4 sends the slice back through
a fix-and-revalidate cycle. Nothing about this pass belongs in the spec repo's `handovers/` — a
slice's live evidence is durable proof later slices cite, not a transient doc.

## 4. Findings — the generation bar routes them

Your dispatch states the generation bar for this pass. Route every finding through it:

- **Clears the bar** → append a phase to the slice's `plan.md` (`### P<id> — <title>` heading +
  `Target:` line, placed in document order) describing the outcome needed — evidence in, fix
  design out. Report `findings`; the loop re-enters, executes the appended phases, and re-runs
  this plan as the next round.
- **Below the bar** (minor, cosmetic, out of scope) → an entry in the slice's close-out report,
  through the tool your dispatch names.
- **Never fix product code in this phase** — with the one exception your dispatch's bar
  states: mechanical residue (comment or formatting fixes with no behaviour change, in files
  the slice's diff already touched) is fixed and committed on the spot, never carded. Never
  make a gate green by weakening what it checks. Mechanical *suite* breakage (a stale
  assertion, a lint finding) is the `dev:test-fixer` sub-agent's; everything else is a finding.
- **When in doubt whether something blocks, report `findings` with the phase appended** — the
  reviewer of that phase is a cheaper judge than a shipped regression.

## 5. Promoting a validated build to prd

This plan proves a build on dev; it does **not** promote the app to prd. Advancing it is the
separate, gated `KubeCoder/Promote-PRD`, which the operator runs — an explicit green light, decoupled
from the per-slice cycle, so one promotion can batch several validated slices, and it carries their
chart and config commits with their images. Mechanics: the deploy repository's
`docs/operations/deploy-operations.md`. What the plan *does* move on prd is facility images, through
a push of the image repository (§2 step 4) — never the app.
