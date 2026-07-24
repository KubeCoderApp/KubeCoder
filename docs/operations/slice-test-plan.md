# Slice test plan — deploy verification for a slice

KubeCoder's deploy-verification procedure: the **slice test plan** that `/run-slice` runs as its
final close-out step, once a slice's tasks are all merged and the sandbox suites are green. This doc
owns the whole strategy — the plan's steps, the devlock lease that serializes dev occupancy, the
operator gate, and how findings resolve.

**Why a slice validates on `kubecoder@dev`.** The sandbox suites (unit + in-process integration) prove
the code against faked or in-process seams, but the only place the full controller→worker→bot→cluster
stack runs for real is a live KubeCoder. That live target is now **`kubecoder@dev`** (namespace
`kubecoder-dev`), a full parallel instance that hosts its own env pods — a push to `main` builds `dev-*`
images and rolls it, so a slice's *end-to-end* proof runs there, off prd. **prd is never touched by
this plan**: it moves only through the gated, manual `Deploy-PRD` promotion
([`deploy-operations.md`](deploy-operations.md)), which the operator runs to advance prd once dev has
proven a build. The pre-push side is the runner's final-verification full-suite pass (green is already
the close-out precondition); there is no separate sandbox E2E harness, so the plan below is entirely
post-push, against dev.

## 1. Gate — request permission to execute the plan

Executing this plan **pushes to `origin/main`, which rolls `kubecoder@dev`**, and pushing/deploying
always requires the operator's explicit green light (root `CLAUDE.md`). So the whole plan sits behind
**one** gate: summarize what will be pushed and which live checks will run against dev, then request the
operator's permission. Nothing below happens without an unambiguous yes — and this single permission
covers the push *and* the live dev tests. There is no separate gate inside the plan. (Promotion to prd
is a distinct, operator-run step outside this plan — see §5.)

## 2. Occupy `kubecoder@dev` under the devlock, then fetch, rebase, push, wait for CI

Once approved, in this repo:

1. **Hold the devlock before occupying `kubecoder@dev`.** Parallel `/run-slice` sessions share the one
   dev instance: every push to `main` redeploys `kubecoder@dev` and rolls its env pods, so two sessions
   validating at once clobber each other. Take the lease first, run backgrounded:
   `KubeCoderSpecs/scripts/devlock.sh hold --purpose "slice NNN <what>"`. It blocks on `flock` until the
   instance is free, then prints `ACQUIRED` and holds the lease until killed; a second session's `hold`
   **blocks until the first releases**. `devlock.sh status` reports whether dev is held and prints the
   holder's note (session, purpose, timestamp). Sessions coordinate **only** through the shared
   `KubeCoderSpecs` mount — there is no cross-process visibility, so the lease is a `flock` on a fixed
   inode beside the script (D179). Liveness is the kernel's: killing the holder (or a session crash) closes its
   fd and releases the lease — **no TTL, no heartbeat, no stale-reclaim**. It is cooperative (nothing
   enforces it at the push boundary) and has one failure mode: a holder the harness never reaps keeps
   the lease with no auto-recovery — read the `dev-holder` note's timestamp to decide whether to break
   it by hand. **Release it** (kill the backgrounded holder) once the validation cycle below is done.
2. **Fetch and rebase onto `origin/main`.** A push from a clone that lags `origin/main` can silently
   revert another slice's live dev change, because the rollout is target-state and digest-pinned (see
   [`deploy-operations.md`](deploy-operations.md), "Concurrent slice sessions share dev"). Rebase so the
   image you ship is a superset of what is already live on dev.
3. **Worker-shared contracts changed? Regenerate the Go contracts first** and commit them, or the
   CI drift gate rejects the push before any image builds
   ([`deploy-operations.md`](deploy-operations.md), "Worker-closure contract changes need a Go
   regen").
4. **Push** with the inline credential helper (`gh` is absent; auth via `$GIT_TOKEN`):
   `git -c credential.helper= -c credential.helper='!f(){ echo username=x-access-token; echo "password=$GIT_TOKEN"; }; f' push origin main`.
5. **Wait for the CI build** — track it, never hand-poll Jenkins:
   `python3 tools/ai_workflow/track_build.py KubeCoder/Build-Main --hash "$(git rev-parse HEAD)"`
   (needs `$JENKINS_TOKEN`; on failure rerun with `--diagnose` for the failure tail). The green build
   rolls `kubecoder@dev`. A red build is a finding — route it per §4 before any live check.

## 3. Live tests — on `kubecoder@dev`, no separate gate

With the new digest deployed to dev, dispatch the `test-agent` to run the slice's live checks against
`kubecoder@dev`: the deploy-owed verification named at planning time (the live-verification residuals in
`verification.json`, plus "the original symptom no longer reproduces" for a fix slice). The
techniques — the controller-API spine, a throwaway env/pod (point it at the disposable
`pvginkel/KubeCoderTestRepo`), the worker SSE channel, `/zfs` inspection, and the wire-proof≠UX-proof
caution (the pixel-level render is the operator's eyeball) — are in
[`live-verification.md`](live-verification.md). Hand the test-agent that pointer; do not read
`live-verification.md` in the orchestrating session — the test-agent reads it. This step needs no
fresh permission; the §1 gate already covered it. Release the devlock when the checks are done.

## 4. Findings

Resolve findings, don't just record them:

- **Significant breakage** — the slice's work is broken, or it broke something else, in a way that
  matters to correct functioning (especially when the slice caused it) → fix **within the slice**:
  author fix task(s) (`/write-task`) and relaunch the runner. The fix re-runs this plan, so it needs
  a **fresh push gate** (§1) and a **fresh devlock hold** (§2) — expect several across a slice that
  iterates toward a clean live pass.
- **Minor or cosmetic** — don't hold the slice: raise a Triage **Inbox** card (tagged `KubeCoder`)
  to be pulled into a related slice later.
- **When in doubt, defer the decision to the operator.**

## 5. Promoting a validated build to prd

This plan proves a build on dev; it does **not** roll prd. Advancing prd is the separate, gated
`Deploy-PRD` job (`Jenkinsfile.deploy-prd`), which the operator runs to `crane`-retag the validated
`dev-{build}` to `prd-*` and reconcile `kubecoder@prd` — no rebuild. It is its own explicit green light,
decoupled from the per-slice cycle (promotions can batch several validated slices). The mechanics are in
[`deploy-operations.md`](deploy-operations.md), "Promotion to prd — the gated `Deploy-PRD` job".
