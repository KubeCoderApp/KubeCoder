# Slice test plan — deploy verification for a slice

KubeCoder's deploy-verification procedure: the **slice test plan** that `/run-slice` runs as its
final close-out step, once a slice's tasks are all merged and the sandbox suites are green. This doc
owns the whole strategy — the plan's steps, the operator gate, and how findings resolve.

**Why KubeCoder verifies post-push, against prd.** KubeCoder has **no isolated per-slice test
environment**. The sandbox suites (unit + in-process integration) prove the code against faked or
in-process seams, but the only place the full controller→worker→bot→cluster stack runs for real is
the live `kubecoder-prd` cluster — so a slice's *end-to-end* proof is post-deploy, against prd. The
pre-push side is the runner's final-verification full-suite pass (green is already the close-out
precondition); there is no separate sandbox E2E harness, so the plan below is entirely post-push.

## 1. Gate — request permission to execute the plan

Executing this plan **pushes to `origin/main`, which rolls prd**, and pushing/deploying always
requires the operator's explicit green light (root `CLAUDE.md`). So the whole plan sits behind
**one** gate: summarize what will be pushed and which live checks will run, then request the
operator's permission. Nothing below happens without an unambiguous yes — and this single permission
covers the push *and* the live tests. There is no separate gate inside the plan.

## 2. Fetch, rebase, push, wait for CI

Once approved, in this repo:

1. **Fetch and rebase onto `origin/main`.** Parallel slice sessions share `main` and the prd
   cluster; a push from a clone that lags `origin/main` can silently revert another slice's live
   change, because the rollout is target-state and digest-pinned (see
   [`deploy-operations.md`](deploy-operations.md), "Concurrent slice sessions share prd"). Rebase so
   the image you ship is a superset of what is already live.
2. **Worker-shared contracts changed? Regenerate the Go contracts first** and commit them, or the
   CI drift gate rejects the push before any image builds
   ([`deploy-operations.md`](deploy-operations.md), "Worker-closure contract changes need a Go
   regen").
3. **Push** with the inline credential helper (`gh` is absent; auth via `$GIT_TOKEN`):
   `git -c credential.helper= -c credential.helper='!f(){ echo username=x-access-token; echo "password=$GIT_TOKEN"; }; f' push origin main`.
4. **Wait for the CI build** — track it, never hand-poll Jenkins:
   `python3 tools/ai_workflow/track_build.py KubeCoder/KubeCoder --hash "$(git rev-parse HEAD)"`
   (needs `$JENKINS_TOKEN`; on failure rerun with `--diagnose` for the failure tail). A red build is
   a finding — route it per §4 before any live check.

## 3. Live tests — no separate gate

With the new digest deployed, dispatch the `test-agent` to run the slice's live checks against prd:
the deploy-owed verification named at planning time (the live-verification residuals in
`verification.json`, plus "the original symptom no longer reproduces" for a fix slice). The
techniques — the controller-API spine, a throwaway env/pod, the worker SSE channel, `/zfs`
inspection, and the wire-proof≠UX-proof caution (the pixel-level render is the operator's eyeball) —
are in [`live-verification.md`](live-verification.md). This step needs no fresh permission; the §1
gate already covered it.

## 4. Findings

Resolve findings, don't just record them:

- **Significant breakage** — the slice's work is broken, or it broke something else, in a way that
  matters to correct functioning (especially when the slice caused it) → fix **within the slice**:
  author fix task(s) (`/write-task`) and relaunch the runner. The fix re-runs this plan, so it needs
  a **fresh push gate** (§1) — expect several across a slice that iterates toward a clean live pass.
- **Minor or cosmetic** — don't hold the slice: raise a Triage **Inbox** card (tagged `KubeCoder`)
  to be pulled into a related slice later.
- **When in doubt, defer the decision to the operator.**
