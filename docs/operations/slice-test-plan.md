# Slice test plan — the test phase's procedure

KubeCoder's deploy-verification procedure. The run loop's **test phase** executes this doc: once a
slice's phases are all merged, the driver dispatches a test-phase session whose instruction is
"read this doc and execute it". The procedure, the gate semantics, and how findings route live
here, not in the dispatch prompt.

**Why a slice validates on `kubecoder@dev`.** The sandbox suites prove the code against faked and
in-process seams; the only place the full controller→worker→bot→cluster stack runs for real is a
live KubeCoder, and `kubecoder@dev` is a full parallel instance with its own env pods that a push
to `main` rolls. **prd's image never moves under this plan** — it advances only through the gated
`Deploy-PRD` promotion (§5).

That is not the same as prd being untouched. A slice whose `Target:` list includes **HelmCharts**
does reach prd: `IaC/HelmCharts` reconciles *every* stage of the release, so the chart half you push
for dev's sake re-renders prd's ConfigMap and restarts prd's controller against the image
`Deploy-PRD` last promoted ([deploy-operations.md](deploy-operations.md) Path 3). §2 step 4 is where
that lands, and it is where to think about it.

## 1. Coordination — the driver-held devlock, no permission gate

**The driver holds the devlock for the whole test-and-doc window** (D179): the `flock` is taken in
the `run_loop.py` process before this phase is dispatched and released only after the doc phase —
a driver crash releases it via fd close. Under that hold, **pushing `origin/main` and rolling
`kubecoder@dev` for this slice's verification is pre-authorized — the lock *is* the coordination;
there is no operator ask and no permission gate in this plan.** Parallel sessions block on the
same flock (`scripts/devlock.sh` in the spec repo; `devlock.sh status` names the holder), so two
sessions can never validate on dev at once ([deploy-hazards.md](deploy-hazards.md)).

What stays outside the pre-authorization: **promoting prd's image**, OpenBao/ESO secret changes,
and standalone `terraform`/`ansible-playbook` runs — operator territory, per
[deploy-operations.md](deploy-operations.md). A HelmCharts push is *inside* the pre-authorization
even though it reconciles prd — the plan requires that push — so prd exposure there is a sequencing
question (§2 step 4), never a permission one.

## 2. Fetch, rebase, push, wait for CI

1. **Fetch and rebase onto `origin/main`**, so the image you ship is a superset of what is already
   live on dev — a push from a lagging clone can revert another session's live dev change
   ([deploy-hazards.md](deploy-hazards.md)). A conflicted rebase goes to the `dev:rebase-agent`
   sub-agent (mechanical, gate-checked); a semantic conflict it escalates is a finding, not yours
   to resolve.

2. **Worker-shared contracts changed? Regenerate the Go contracts and commit them first**, or the
   CI drift gate rejects the push before any image builds ([ci-gates.md](ci-gates.md)).

3. **Re-validate the rebased tree.** Your dispatch carries the driver's loop-tail gate sweep —
   `kc project lint` + `build` + `test`, per component, commit-stamped: green rows there are
   established fact, not yours to re-run at entry. The rebase voids that: it produced a tree
   nothing has run against, and the next check otherwise is CI — after the push. Re-run
   `kc project lint`, `build` and `test` (the full cross-component sweep including the manual's
   `mkdocs build --strict`) on the rebased tree. **A branch whose gates are red is not pushed**,
   no special cases — mechanical breakage goes to the `dev:test-fixer` sub-agent, anything else
   routes as a finding (§4) without pushing. Slice 099 pushed three rebase-only breaks this way;
   one reached prd and took IoTSupport down for ~25 minutes.

4. **Push — every repo the slice touched, not just this one.** The plan's `Target:` lines name
   any sibling repos (HelmCharts, DockerImages, Ansible, …); push each repo's local commits too,
   using the inline credential helper form in
   [deploy-operations.md](deploy-operations.md). A reviewed-but-unpushed sibling commit silently
   never reaches the deploy it was meant for — slice 125's HelmCharts commit crash-looped the
   dev controller exactly this way.

   **The HelmCharts push is the one that reaches prd**, per the preamble: prd's controller restarts
   on it, against the image `Deploy-PRD` last promoted. Where the chart change is coupled to a
   controller field this slice adds, that restart crashloops prd until the promotion catches up —
   [config-key-rollout.md](config-key-rollout.md) has the orderings that avoid it where one exists
   (for a required, no-default key none does; the window is real and accepted). Take that exposure
   knowingly rather than by surprise: **once the chart deploy lands, look at prd's controller pod
   the same way you look at dev's**, and if it is down, that is a live prd outage to report, not a
   dev artefact. This exact shape took prd down on two consecutive days — slices 135 and 140,
   2026-08-06/07.

   **The driver checks this before the doc phase**, over every repo the run recorded as touched
   (`origin/<base>..<base>`, spec repo excluded): a repo left behind comes back to your session
   as a nudge — push what is owed, in whatever order the repos need — and past the second nudge
   the run bails `unpushed` (the dev plugin's `run-loop.md`). The order is yours to
   choose; the driver never pushes for you.

5. **Wait for the CI build** with `track_build.py` — never hand-poll Jenkins; the command is in
   [deploy-operations.md](deploy-operations.md). The green build rolls `kubecoder@dev`. A red
   build routes per §4 before any live check.

**Waiting mechanics, every step:** a backgrounded command is waited on via the harness's
background-task notification or `kill -0 <pid>` on a pid captured at launch — never by polling
`pgrep -f` with a pattern that appears in the polling command's own line: the guard matches the
polling shell itself, can never go false, and spins forever.

## 3. Live tests on `kubecoder@dev`

With the new digest deployed, run the slice's live checks against `kubecoder@dev`: every
verification item the sandbox suites could not prove (live-deploy residuals in
`verification.json`, plus "the original symptom no longer reproduces" for a fix slice). The
access spine — port-forward, bearer token, env-pod naming — is
[live-verification.md](live-verification.md); read it rather than re-deriving access.

**Check off `verification.json` as you go**: per item, a verdict with the evidence that earned it.

**The artifacts go in the slice folder**, so the evidence moves to `slices/completed/` with the
slice:

- findings → `<slice_dir>/live_verification_r<n>.md`
- the check-off → `verification.json` itself (committed, staged by name)

`<n>` is the test round, starting at 1 and incrementing each time §4 sends the slice back through
a fix-and-revalidate cycle. Nothing about this pass belongs in `../KubeCoderSpecs/handovers/` —
a slice's live evidence is durable proof later slices cite, not a transient doc.

## 4. Findings — the generation bar routes them

Your dispatch states the generation bar for this pass. Route every finding through it:

- **Clears the bar** (the first pass absorbs small in-scope touch-ups; later passes blocking
  breakage only) → append a phase to the slice's `plan.md` (`### P<id> — <title>` heading +
  `Target:` line, placed in document order) describing the outcome needed — evidence in, fix
  design out. Report `findings`; the loop re-enters, executes the appended phases, and re-runs
  this plan as the next round.
- **Below the bar** (minor, cosmetic, out of scope) → one line in your verdict's `cards` list;
  the close-out files it on the issue tracker.
- **Never fix product code in this phase** — with the one exception your dispatch's bar
  states: mechanical residue (comment or formatting fixes with no behaviour change, in files
  the slice's diff already touched) is fixed and committed on the spot, never carded. Never
  make a gate green by weakening what it checks. Mechanical *suite* breakage (a stale
  assertion, a lint finding) is the `dev:test-fixer` sub-agent's; everything else is a finding.
- **When in doubt whether something blocks, report `findings` with the phase appended** — the
  reviewer of that phase is a cheaper judge than a shipped regression.

## 5. Promoting a validated build to prd

This plan proves a build on dev; it does **not** promote prd's image. Advancing that image is the
separate, gated `Deploy-PRD` promotion, which the operator runs — an explicit green light, decoupled
from the per-slice cycle, so one promotion can batch several validated slices. Mechanics:
[deploy-operations.md](deploy-operations.md). What the plan *does* move on prd is chart-side config,
through the §2 step 4 push — never the image.
