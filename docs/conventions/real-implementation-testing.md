# Real-implementation testing — fake only what we don't control

The operator's standing rule for every test suite in this project:

> **The only thing we mock is external third-party services. Everything under our control — the
> binaries we invoke, the services we own, the infrastructure we run — is exercised for real in
> tests, with fully scripted setup and teardown.**

## Why this is policy

Two bodies of evidence, one from outside this project and one from inside it:

- The operator's previous project (Python backend + React frontend) started with a fully mocked
  backend; the suite was killed ~20% into the project as unworkable and rewritten against the real
  backend with in-spec data setup and transaction rollback. Quality transformed. The lesson
  generalizes: a mock encodes the author's *imagination* of a component, so a suite of mocks can
  only ever prove the code agrees with itself.
- KubeCoder's own escaped-defect history (2026-07-04 audit): **35 defects shipped green through
  plan-review + code-review + verification and broke in live use, across 55 completed slices** — and
  in ~20 of the 35, the escape mechanism was a faked seam whose behavior diverged from the real
  component (tmux ×4, VS Code, Telegram, git, dev-tunnels, bash, Go's `http.Server`, the k8s
  scheduler). Fakes of things we control were the workflow's single biggest defect source.

## What counts as controlled vs external

**Controlled — test against the real thing** (with throwaway instances + scripted setup/teardown):

- Binaries we invoke: **tmux** (throwaway server: `tmux -L <socket>`), **git** (scratch repos in
  `t.TempDir()`/`tmp_path`), shells, the `code` CLI's local behavior.
- Our own components: the controller app (in-process ASGI for consumers' tests), the worker binary,
  the contracts package.
- Infrastructure we run: the Kubernetes cluster (a real API surface — testing approach is an open
  architecture decision, see Current state), filesystems, anything we could stand up in a container.

**External — fake at the boundary, as thin as possible:**

- Telegram's Bot API (network transport recorded; PTB pipeline itself runs real — the bot suite
  already does this correctly).
- GitHub's API, Microsoft's dev-tunnel relay, Anthropic's API.
- For these, fake the *wire*, not the client library, and shape recorded/captured payloads from
  real interactions where they exist.

## The availability rule — make it available, don't work around it

A change that cannot be tested against the real controlled component is **not implementable as
briefed**. The dev agent's duty, in order:

1. **Self-serve where the sandbox permits.** Inside KubeCoder-provisioned env pods, `sudo apt` is
   granted NOPASSWD precisely so an agent installs a missing tool instead of faking around it.
   (The KubeCoder dev host itself has no sudo — there, step 2 applies.)
2. **Demand availability.** If self-serve isn't possible (no grant, a daemon, a cluster, a CI image
   missing the binary), **stop and require the orchestrator/operator to make it available** — in the
   sandbox and in CI. Getting a tool installed is cheap; an escaped defect re-triggers the whole
   machine (re-brief → plan → review → live re-test → hotfix → new tickets).
3. **Refuse the fake.** A brief or test plan that forces a fake of a controlled component is a
   policy conflict to raise in the questions round, not to comply with. Demand a test plan that
   allows the real thing.

Only when the real interaction is *genuinely* unobservable pre-deploy (a human-visible rendering, a
prod-cluster rollout, an image build the sandbox can't run) does the deploy-owed live-verification
path apply — named at acceptance time, tracked as a Triage card, verified on deploy.

## Current state and migration

The suites predate this policy; each subproject's `CLAUDE.md`/`docs/testing.md` describes what its
suite does **today**. Divergences are tracked as Triage cards and close through ordinary slices:

- **worker** — subprocess/tmux/git seams are faked (`worker/docs/testing.md`). tmux and git are
  controlled, installable binaries; the suite should drive them for real (throwaway `tmux -L`
  servers, scratch repos). CI's `golang:1.24-bookworm` stage must install tmux as part of the same
  migration. Until that slice lands, the external-surface probe rule (dev-agent definitions) is the
  interim floor: probe the real binary ad hoc, shape fixtures from captured output.
- **controller** — the **accepted approach (operator ruling, 2026-07-04)**: `FakeCoreV1` backs the
  unit suite, and the **real cluster is available to agents and used for live tests** (the
  kubeconfigs in the sandbox; disruptive actions are fine pre-production — see root `CLAUDE.md`).
  This compromise is settled policy for now — do not stall controller work on it, and do not
  re-litigate it per slice. A structured real-k8s suite tier (envtest/kind/vcluster/…) is parked
  exploration the operator may pick up later (Triage #148); it is explicitly **non-blocking**.
- **bot** — closest to policy: the real PTB pipeline runs with only the network transport recorded
  (Telegram is external — correct). Its `FakeController` fakes a component we control; migrating to
  the real controller app in-process is the remaining gap.

**Interaction with the change workflow:** the dev-agent definitions (external-surface probes,
wiring-pair tracing) and the `/major-change`/`/minor-change` checkpoints enforce this policy at
plan, implementation, review, and verification time. When a subproject's *current* conventions
still mandate a fake of a controlled component, agents follow the current conventions for suite
consistency **and** raise the divergence — silently extending a legacy fake to new surface area is
how the defect class persists.
