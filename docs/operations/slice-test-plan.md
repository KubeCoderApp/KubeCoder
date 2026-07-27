# Slice test plan — the deploy verification a slice closes out with

KubeCoder's deploy-verification procedure: what `/run-slice` runs as its final close-out step, once
a slice's tasks are all merged and the sandbox suites are green. This doc owns the whole strategy —
the gate, the devlock lease that serializes dev occupancy, the steps, and how findings resolve.

**Why a slice validates on `kubecoder@dev`.** The sandbox suites prove the code against faked and
in-process seams; the only place the full controller→worker→bot→cluster stack runs for real is a
live KubeCoder, and `kubecoder@dev` is a full parallel instance with its own env pods that a push to
`main` rolls. **prd is never touched by this plan** — it moves only through the gated `Deploy-PRD`
promotion (§5). The pre-push side is the runner's final-verification full-suite pass, which is
already a close-out precondition; there is no separate sandbox E2E harness, so everything below is
post-push.

## 1. Gate — request permission to execute the plan

Executing this plan **pushes to `origin/main`, which rolls `kubecoder@dev`**, and pushing always
requires the operator's explicit green light (root `CLAUDE.md`). The whole plan therefore sits
behind **one** gate: summarize what will be pushed and which live checks will run against dev, then
ask. Nothing below happens without an unambiguous yes — and that single permission covers the push
*and* the live dev tests. There is no second gate inside the plan.

## 2. Hold the devlock, then fetch, rebase, push, wait for CI

1. **Take the devlock before occupying `kubecoder@dev`** (D179). Parallel `/run-slice` sessions
   share the one dev instance, and every push redeploys it and rolls its env pods, so two sessions
   validating at once clobber each other ([deploy-hazards.md](deploy-hazards.md)). Run the holder
   backgrounded:

   ```bash
   KubeCoderSpecs/scripts/devlock.sh hold --purpose "slice NNN <what>"
   ```

   It blocks on `flock` until the instance is free, prints `ACQUIRED`, and holds the lease until
   killed; a second session's `hold` blocks until the first releases. `devlock.sh status` reports
   whether dev is held and prints the holder note (session, purpose, timestamp, pid).

   Sessions coordinate **only** through the shared `KubeCoderSpecs` mount — there is no
   cross-process visibility, so the lease is a `flock` on a fixed inode beside the script. Liveness
   is the kernel's: killing the holder, or a session crash, closes its fd and releases the lease.
   No TTL, no heartbeat, no stale-reclaim. It is cooperative — nothing enforces it at the push
   boundary — and has one failure mode: a holder the harness never reaps keeps the lease with no
   auto-recovery, so read the holder note's timestamp to decide whether to break it by hand.
   **Release it** by killing the backgrounded holder once the cycle below is done.

2. **Fetch and rebase onto `origin/main`**, so the image you ship is a superset of what is already
   live on dev. A push from a lagging clone can revert another session's live dev change
   ([deploy-hazards.md](deploy-hazards.md)).

3. **Worker-shared contracts changed? Regenerate the Go contracts and commit them first**, or the
   CI drift gate rejects the push before any image builds ([ci-gates.md](ci-gates.md)).

4. **Re-validate the rebased tree.** The suites went green on the pre-rebase tree; the rebase
   produced a tree nothing has run against, and the next check otherwise is CI — after the push.
   Re-run `scripts/preflight.py` and the root gate (`tools/run_tests.py`, the full cross-project
   sweep including the manual's `mkdocs build --strict`); a red result is resolved before anything
   is pushed. Slice 099 pushed three rebase-only breaks this way; one reached prd and took
   IoTSupport down for ~25 minutes.

5. **Push**, using the inline credential helper form in
   [deploy-operations.md](deploy-operations.md).

6. **Wait for the CI build** with `track_build.py` — never hand-poll Jenkins; the command is in
   [deploy-operations.md](deploy-operations.md). The green build rolls `kubecoder@dev`. A red build
   is a finding: route it per §4 before any live check.

## 3. Live tests on `kubecoder@dev` — no separate gate

With the new digest deployed, dispatch the `test-agent` to run the slice's live checks against
`kubecoder@dev`: the deploy-owed verification named at planning time (the live-verification
residuals in `verification.json`, plus "the original symptom no longer reproduces" for a fix slice).
Hand it [live-verification.md](live-verification.md) as a pointer — the test-agent reads it, the
orchestrating session does not. This step needs no fresh permission; the §1 gate covered it.
Release the devlock when the checks are done.

**The dispatch is a prompt, not a file.** Name the checks, the target and the artifact paths in the
sub-agent's prompt, the way the runner's in-sandbox pass does (`TEST_AGENT_PROMPT` in
`tools/ai_workflow/task_runner.py`). Do not write the briefing to disk first: re-typing the access
spine — port-forward, bearer token, env-pod naming — duplicates
[live-verification.md](live-verification.md), which the test-agent is already reading, and leaves an
instruction file loose in the tree that reads like a record.

**The artifacts go in the slice folder**, alongside the in-sandbox pass's `test_findings.md`, so the
evidence moves to `slices/completed/` with the slice:

- findings → `<slice_dir>/live_verification_r<n>.md`
- verdict → `<slice_dir>/live_agent_result_r<n>.json`

`<n>` is the live round, starting at 1 and incrementing each time §4 sends the slice back through a
fix-and-revalidate cycle. Nothing about this pass belongs in `../KubeCoderSpecs/handovers/` — that
folder is for transient docs that get deleted ([card-overflow-docs.md](../conventions/card-overflow-docs.md)),
and a slice's live evidence is the opposite: it is the durable proof the slice worked, and later
slices cite it. Evidence parked there has already been lost once (a deleted `077` handover left
slice 100's sourcing dangling).

## 4. Findings

Resolve findings, don't just record them:

- **Significant breakage** — the slice's work is broken, or it broke something else, in a way that
  matters to correct functioning (especially when the slice caused it) → fix **within the slice**:
  author fix task(s) (`/write-task`) and relaunch the runner. The fix re-runs this plan, so it needs
  a **fresh push gate** (§1) and a **fresh devlock hold** (§2) — expect several across a slice that
  iterates toward a clean live pass.
- **Minor or cosmetic** — don't hold the slice: raise a Triage Inbox card tagged `KubeCoder`, to be
  pulled into a related slice later.
- **When in doubt, defer the decision to the operator.**

## 5. Promoting a validated build to prd

This plan proves a build on dev; it does **not** roll prd. Advancing prd is the separate, gated
`Deploy-PRD` promotion, which the operator runs — its own explicit green light, decoupled from the
per-slice cycle, so one promotion can batch several validated slices. Mechanics:
[deploy-operations.md](deploy-operations.md).
