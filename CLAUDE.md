# KubeCoder

KubeCoder runs per-project dev environments in Kubernetes. Eight components live in this repo: the
**controller** (FastAPI control plane — the brain), the **worker** (in-pod agent, Go — daemon plus
the `kc` CLI), the **bot** (Telegram adapter), the **mcp-server** (north-facing MCP adapter, the
bot's twin), **tunnel-reclaim** (the controller pod's dev-tunnel reclaim sidecar), the shared
**`kubecoder-contracts`** package, and two VS Code extensions — the in-pod **vscode-extension**
(session restore) and the UI-side **vscode-desktop** (the fleet's desktop control surface). Ten
images build here, from this repo's own `Jenkinsfile`: the nine a deployment runs, its environments'
Samba among them, and the stand-in `claude` the worker's suite drives. The dev container's and the
toolchain sidecars' images are not among them: they are configuration (D217).
The MVP is done; the repo runs in maintenance mode.

**Every code change goes through the slice workflow** — `/dev:triage` → `/dev:plan-slice` →
`/dev:run-slice`. It is the `dev` plugin, installed from the `aiworkflow` marketplace
(`pvginkel/AIWorkflow`), and it is not vendored here: the skills, agents, scripts and contract docs
all live in `plugins/dev/` there — start at its `docs/run-loop.md`, which the installed plugin
carries under `~/.claude/plugins/cache/aiworkflow/dev/<version>/`. Do not edit application code ad
hoc unless the operator explicitly tells you to — the one standing instruction of that kind is the
operator's nightly **card pass**. **A finding against the workflow itself** — its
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

**KubeCoder's own chart**, which anyone else installs it from, is in the sibling `../HelmCharts`
(`KubeCoderApp/HelmCharts`), with the install steps. **That repository is public, and what is pushed
there can't be taken back:** nothing in it, a commit message included, holds a secret or names the
homelab or a private repository. Each push of it is scanned first
([`docs/operations/slice-test-plan.md`](docs/operations/slice-test-plan.md)).

The **deploy repo** is the sibling `../KubeCoderDeploy`: the chart that dev and prd run, each stage's
configuration, and the pages about KubeCoder as the operator runs it, in its `docs/`, from
`docs/index.md`. They hold what tells dev and prd apart, how a change reaches each of them and what
goes wrong there, the order for a new `controllerConfig` key, the live checks on a running instance,
and making the cluster identities again. **A phase that lands outside this repo follows its
`docs/conventions/cross-repo-tasks.md`.** The pages in this repo's own `docs/` are about the product
alone.

**Commit straight to `main`, as you go — don't ask.** One-person shop: no PRs, no "shall
I commit?" checkpoints. Commit each coherent piece yourself, small and often, in whichever repo it
lives. **`../KubeCoderSpecs` is one working tree shared by several parallel sessions** — commit
there by path (`git commit -- <paths>`), and re-read `decisions.md` right before appending.

**Pushing `main` rolls `kubecoder@dev`, and the run loop arranges that itself** — `run_loop.py`
takes the spec repo's devlock for its last step, the test phase, and pushes under that hold. **Never
`git push` yourself, in any repo: only the run loop pushes autonomously.** Every other session
ends its work at the commit — no push, no build tracking — and leaves pushing to the operator's
explicit request; an unrequested push is an unrequested deploy. **Deploying to prd always
requires the operator's explicit green light** — that gate lives in the deploy repo's
`docs/operations/deploy-operations.md`, with the mechanics; the hazards are in `deploy-hazards.md`
beside it.

## Documentation

Project design + conventions live in **`docs/`** — one `docs/` per scope (the root for
cross-cutting design, plus one per subproject), organized as small topic docs indexed by each
scope's `index.md`. Rules and upkeep: [`docs/documentation-model.md`](docs/documentation-model.md).
`DNNN` ids are stable anchors; `../KubeCoderSpecs/decisions.md` is only the thin index pointing at
the doc that holds each decision.

The **user-facing manual** is a second scope: `manual/` (an MkDocs site that every KubeCoder serves
at `/help/`). **A slice that changes user-visible behavior — `config.yaml` /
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
- **Document the mechanism, not the toolchains** (D217). Every image an environment runs is user
  configuration KubeCoder does not own: no doc asserts what one contains, and nothing KubeCoder
  ships into an environment — the per-env preamble, `kc`'s help, the manual — names a toolchain,
  even in a command example. Read
  [`docs/conventions/toolchain-scope.md`](docs/conventions/toolchain-scope.md) before deciding a
  sentence is exempt.
- **Name no deployment** (D314). Docs, the manual, comments and shipped defaults name no host, node,
  registry or private repository of the operator's: samples are made up, on `example.com`. What
  keeps its real names, this file among it: [`docs/documentation-model.md`](docs/documentation-model.md).
- **Testability is critical.** A feature without a test is incomplete.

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
- **KubeCoder reads its Secrets by name, and its chart makes none.** The operator's deployment gets
  them from OpenBao through External Secrets, so there never hand-roll one.
- **The controller REST API is the boundary** (D043). The **worker daemon** originates nothing —
  it never dials the controller; the controller pulls. What calls northward is a **principal**, not
  a binary: in-pod clients scoped to their own env (`kc`, the VS Code extension; D101) and, in a
  `fleetAdmin` pod, the MCP adapter's fleet-wide bearer (D258). Who holds which credential:
  [`docs/architecture/wire-surfaces.md`](docs/architecture/wire-surfaces.md).

## The node is taint-dedicated — pods must opt in

The node that holds the environments' storage carries a `NoSchedule` taint (D044): env pods and the
controller tolerate exactly that taint, placement comes from the storage PV's anchor rather than a
`nodeSelector`, and the bot and the MCP adapter are unpinned
([`docs/platform/node-placement.md`](docs/platform/node-placement.md)).

## Dogfooding: the dev environment + test repo

- **Dev and test environments go on the scratch repository.** Treat it as disposable — it exists to
  exercise KubeCoder (throwaway envs, live verification, end-to-end tests), not to hold anything you
  need to keep. Which repository it is, and how to drive an environment on it, is the deploy repo's
  `docs/operations/live-verification.md`.
- **Shut an environment down when you're done with it — do not delete it.** Stopping frees the
  resources and leaves the env restartable; deletion throws the setup away for no gain.

## Issue tracking

Work is tracked in the operator's YouTrack, as the `kubecoder:youtrack-usage` skill describes;
KubeCoder's issues are the ones in the **KubeCoder** project — act only on those, but for the card a
node change becomes, below. **Issue writes need no confirmation** — filing, commenting on and
editing issues is pre-authorized (sessions co-own the tracker, and a slice folder without an issue
is invisible to the operator); only pushing needs their word. Keep descriptions within the word
limits set in the skill; when an issue needs more, park the detail in an issue-linked handover doc —
format in [`docs/conventions/card-overflow-docs.md`](docs/conventions/card-overflow-docs.md) — and
leave a one-line pointer in the issue.

**What a slice needs changed on a node becomes a card in the project ANS** — a label, a taint, a
package, an AppArmor profile, a disk. The slice does not make that change itself: it is a later
piece of work of its own, and until it is done no stage's configuration may name what the node
doesn't have.

## When in doubt

The operator prefers clarifying questions over silent assumptions. If a decision has downstream
consequences, ask before acting.
