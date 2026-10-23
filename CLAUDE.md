# KubeCoder

KubeCoder runs per-project dev environments in Kubernetes. Eight components live in this repo: the
**controller** (FastAPI control plane — the brain), the **worker** (in-pod agent, Go — daemon plus
the `kc` CLI), the **bot** (Telegram adapter), the **mcp-server** (north-facing MCP adapter, the
bot's twin), **tunnel-reclaim** (the controller pod's dev-tunnel reclaim sidecar), the shared
**`kubecoder-contracts`** package, and two VS Code extensions — the in-pod **vscode-extension**
(session restore) and the UI-side **vscode-desktop** (the fleet's desktop control surface). The
chart that deploys it is in `/work/KubeCoderDeploy`; the eight component images build here, from
this repo's own `Jenkinsfile` — which also builds a ninth that is no component, the stand-in
`claude` the worker's suite drives — while the dev container and toolchain
sidecar images live in `/work/DockerImages`; the node it runs on is provisioned in
`/work/Ansible` — a phase that lands in one of those follows
[`docs/conventions/cross-repo-tasks.md`](docs/conventions/cross-repo-tasks.md).
The MVP is done; the repo runs in maintenance mode.

**Every code change goes through the slice workflow** — `/dev:triage` → `/dev:plan-slice` →
`/dev:run-slice`. It is the `dev` plugin, installed from the `aiworkflow` marketplace
(`pvginkel/AIWorkflow`), and it is not vendored here: the skills, agents, scripts and contract docs
all live in `plugins/dev/` there — start at its `docs/run-loop.md`, which the installed plugin
carries under `~/.claude/plugins/cache/aiworkflow/dev/<version>/`. Do not edit application code ad
hoc unless the operator explicitly tells you to — the one standing instruction of that kind is the
nightly **card pass**, which resolves low-to-medium-risk tracker tasks fleet-wide through worker
sessions and closes them under `AI Resolved`. It lives in `pvginkel/Automation`, the home of the
fleet-wide automation, and runs from that project's environment. **A finding
against the workflow itself** — its
driver scripts, skills or docs — is never a KubeCoder slice: it is filed as an **operator action**
and is worked from the orchestrator session, because a run-slice session editing the driver would
be editing the process executing it.

## Specs + layout

The **source of truth** is the sibling specs repo `../KubeCoderSpecs`: `slices/NNN_slug/`
(per-change slices — new ones land in `slices/backlog/`, finished ones move under
`slices/{completed,deferred,cancelled}/`, the MVP component docs under `slices/archive/`),
`decisions.md` (the thin `DNNN` decision index — read before overruling anything). **Transient
docs** (handovers, scratch plans) live in `../KubeCoderSpecs/handovers/`, never in this repo. The
two wire contracts are **this** repo's — `docs/api/*.md`, indexed from `docs/index.md` — so a
contract edit lands on the same phase branch as the code it binds.

**Commit straight to `main`, as you go — don't ask.** One-person homelab shop: no PRs, no "shall
I commit?" checkpoints. Commit each coherent piece yourself, small and often, in whichever repo it
lives. **`../KubeCoderSpecs` is one working tree shared by several parallel sessions** — never
`git add -A` there; stage files by name and check the `add`'s exit code (one stale pathspec aborts
the whole add, and the commit that follows is empty), and re-read `decisions.md` right before
appending. A parallel session's commit that sweeps up your specs files is an accident of the shared
tree, not another agent working your change.

**Pushing `main` rolls `kubecoder@dev`, and the run loop arranges that itself** — `run_loop.py`
takes the spec repo's devlock across its test and doc phases and pushes under that hold. **Never
`git push` yourself, in any repo: only the run loop pushes autonomously.** Every other session
ends its work at the commit — no push, no build tracking — and leaves pushing to the operator's
explicit request; an unrequested push is an unrequested deploy. **Deploying to prd always
requires the operator's explicit green light** — that gate lives in
[`docs/operations/deploy-operations.md`](docs/operations/deploy-operations.md), with the
mechanics and hazards.

## Documentation

Project design + conventions live in **`docs/`** — one `docs/` per scope (the root for
cross-cutting design, plus one per subproject), organized as small topic docs indexed by each
scope's `index.md`. Rules and upkeep: [`docs/documentation-model.md`](docs/documentation-model.md).
`DNNN` ids are stable anchors; `../KubeCoderSpecs/decisions.md` is only the thin index pointing at
the doc that holds each decision.

The **user-facing manual** is a second scope: `manual/` (an MkDocs site served at
`https://kubecoder.home/help/`). **A slice that changes user-visible behavior — `config.yaml` /
`project.yaml` keys, bot controls, `kc` commands, lifecycle semantics — updates the manual page
that covers it, in that slice.** Rules, the `mkdocs build --strict` gate and the full rule:
[`docs/conventions/operator-manual.md`](docs/conventions/operator-manual.md).

## Design philosophy

- **Clean breaking changes** on internal interfaces. Everything here deploys together and has no
  external consumers below the wire contracts: fix the callers; no shims, adapters, or
  optional-param compatibility layers. Changes to the **external surfaces** (the `docs/api/*.md`
  wire contracts, storage layouts) follow
  [`docs/conventions/change-discipline.md`](docs/conventions/change-discipline.md).
- **No tombstones.** Delete replaced code completely — no commented-out blocks, no "moved to X"
  stubs, no deprecated re-exports.
- **Nits are culled, not reworded.** A nit-level finding about comment or doc prose — a restated
  predicate, an over-claiming docstring, a redundant clause — is resolved by deleting the clause;
  load-bearing documentation is kept and corrected. Doc nits are not operator decisions: ground
  them, make the call, ship the edit, and report what you decided.
- **Environments are dormant most of the time.** Most envs are stopped, and the common fault path
  is a long-dormant env failing to cold-start after a rollout — not a manual edit-then-restart.
  Recomposition has a dozen triggers (fresh start, create, OS/package updates, OOM, a prd rollout),
  so lifecycle and error handling weight cold start and rolls as the common case.
- **Document the mechanism, not the toolchains.** Every image an environment runs — its toolchains
  and the dev image alike — is user configuration KubeCoder does not own: it states requirements,
  never contents (D217). No doc here asserts what one contains or which caches it declares, and
  nothing KubeCoder ships into an environment whose configuration it cannot know — the per-env
  preamble, `kc`'s own help, the manual — asserts it or names a toolchain in a command example.
  Prose whose subject is *this* repo's own environment is where the rule stops, and
  [`docs/conventions/toolchain-scope.md`](docs/conventions/toolchain-scope.md) draws that line —
  read it before deciding a sentence is exempt.
- **Testability is critical.** A feature without a test is incomplete.
- **Fail-safe over CLI internals.** A fix around Claude Code's CLI or stream-json behaviour takes the
  blunt robust option — over-wait, never drop data — over one keyed on an undocumented flag, a field
  read out of the bundle, or a status text whose meaning varies by code path; a small delay is an
  accepted cost. Present the precise option as the alternative, not the default.

## Conventions

- **uv** for Python: `controller/`, `bot/`, `mcp-server/`, `tunnel-reclaim/` and the shared
  `packages/kubecoder-contracts` are one uv workspace. **The worker is a standalone Go module**
  under `worker/`, and **`vscode-extension/` and `vscode-desktop/` are two independent Node
  projects** sharing no lockfile and in no npm workspace — all three outside the uv workspace.
  Layout and build: [`docs/conventions/uv-workspace.md`](docs/conventions/uv-workspace.md).
- **Route toolchain commands through `cexec`.** The dev container has no `uv`, `go`, `ruff`,
  `pytest` or `mkdocs` on its PATH — those live in sibling toolchain containers, so Python and Go
  commands run as `cexec python uv run …` and `cexec go go test …` (`npm` and `node` are the
  exception, both at `/usr/bin`). A bare `uv run …` or `go …` in `docs/` or in a subproject
  `CLAUDE.md` is correct for CI, which runs in containers that have them, and fails as written
  here — prefix it.
- **No database.** Env state lives in Kubernetes objects labelled `homelab.local/env-id` (plus
  `app.kubernetes.io/managed-by=kubecoder`); the controller reconciles from the cluster, the bot
  and the MCP adapter from the controller.
- **Secrets are ESO-backed** (External Secrets Operator → OpenBao). Never hand-roll Secrets.
- **The controller REST API is the boundary** (D043). The **worker daemon** serves a per-env-token
  REST surface and originates nothing — it never dials the controller; the controller pulls. What
  the rule allows northward is a **principal**, not a binary: an in-pod client calling surface ①
  scoped to its own env (D101) — the `kc` CLI (`env restart`, `env stop`, `env rename`,
  `env describe`, `catalog`, `status`, `timer`) and the VS Code extension — bearing the per-env
  self-action token, `kc catalog` alone bearing none (D182). A pod granted the **`fleetAdmin`** capability
  holds a *second* northward credential beside that one — the MCP adapter's shared static bearer,
  fleet-wide and not surface ① at all (D258,
  [`docs/platform/fleet-admin.md`](docs/platform/fleet-admin.md)); the self-action token and its
  whitelist are untouched by it.

## srvk8s4 is taint-dedicated — pods must opt in

The node KubeCoder runs on carries a `NoSchedule` taint (`homelab.local/performance=high`; D044).
Env pods carry the exact-match toleration from `placement.tolerations`; the controller Deployment
carries that same one taint and no other, so a cordon holds it back too (D050). Placement comes from
the ZFS PV storage anchor, not a hand-written `nodeSelector`; the bot and the MCP adapter
are unpinned. Detail:
[`docs/platform/node-placement.md`](docs/platform/node-placement.md).

## Dogfooding: the dev environment + test repo

- **`pvginkel/KubeCoderTestRepo` is the scratch-pad target.** Point dev/test environments at it and
  treat it as disposable — it exists to exercise KubeCoder (throwaway envs, live verification,
  end-to-end tests), not to hold anything you need to keep.
- **Shut an environment down when you're done with it — do not delete it.** Stopping frees the
  resources and leaves the env restartable; deletion throws the setup away for no gain.

## Issue tracking + notifications

Work is tracked in the operator's YouTrack, as the `kubecoder:youtrack-usage` skill describes;
KubeCoder's issues are the ones in the **KubeCoder** project — act only on those. **Issue writes
need no confirmation** — filing, commenting on and editing issues is pre-authorized (sessions
co-own the tracker, and a slice folder without an issue is invisible to the operator); only pushing
needs their word. Keep descriptions within the word limits set in the skill; when an issue needs
more, park the detail in an issue-linked handover doc — format in
[`docs/conventions/card-overflow-docs.md`](docs/conventions/card-overflow-docs.md) — and leave a
one-line pointer in the issue.
Push notifications reach the operator through the environment's `notification` MCP tool
(`mcp__kubecoder-worker__notification`) — ask for one in plain words; there is no in-repo
notification script. The separately registered `telegram` MCP server is an unrelated intercom that
broadcasts to every chat it knows; it is never the operator path.

## When in doubt

The operator prefers clarifying questions over silent assumptions. If a decision has downstream
consequences, ask before acting.
