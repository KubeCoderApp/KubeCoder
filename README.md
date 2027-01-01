# KubeCoder

A controller that spins up **per-project dev environments** in Kubernetes — repos
cloned into `/work` on a durable shared home, credentials projected as env vars,
optional toolchain and service sidecars alongside — then leaves them idle until the
operator connects in (Remote-SSH or the VS Code tunnel). A new environment comes up
with no Claude Code session running: sessions are started on request, run under tmux,
and the worker restores the ones its registry tracks on the next boot. Work is always
operator-initiated; an environment is created from a GitHub reference, and its
configuration comes from the repo's `.kubecoder/config.yaml`.

This repo holds the **application code**. Requirements, API contracts, and decisions
live in [`../KubeCoderSpecs`](../KubeCoderSpecs) — that is the source of truth.

## The components

Three ship as chart Deployments:

- **controller** — headless HTTP control plane; the brain. All k8s orchestration,
  ESO secret projection, the admission gate, env lifecycle. Env state lives in **k8s
  objects labelled `homelab.local/env-id` — there is no database.**
- **bot** — a BotFather-style Telegram menu; a pure adapter that reconciles from the
  controller.
- **mcp-server** — the north-facing MCP adapter; the bot's twin, exposing env,
  project, Claude-session, timer and file tools to an autonomous MCP client — including the
  agent inside an environment granted the `fleetAdmin` capability.

One rides in the controller's pod as a sidecar:

- **tunnel-reclaim** — a loopback-only actuator that runs the VS Code `code` CLI's
  `tunnel unregister` to release a dev-tunnel reservation the controller's reaper picks.

Two ship inside the environment pod:

- **worker** — a Go in-pod agent (its own `scratch` image, mounted read-only as an
  ImageVolume): a daemon that clones repos, sets up and resumes Claude, and runs the
  capabilities the deployment composes — the sshd transport, the code tunnel — plus the
  `kc` CLI the operator and Claude drive it with.
- **vscode-extension** — carries the environment's state into the VS Code window
  attached to its pod: one re-attached terminal panel per live session on startup,
  plus this environment's warnings and the restart the operator presses to act on them.

One runs on the operator's own machine:

- **vscode-desktop** — a second VS Code extension, this one UI-side: the whole fleet and
  its timers in its own Activity Bar panel, live off the controller's state stream, with the fleet's
  verbs on the rows. It works in a window attached to nothing, is installed from
  `kubecoder.home` rather than a marketplace, and keeps itself current from there.

All but tunnel-reclaim share **`packages/kubecoder-contracts`**, the Pydantic wire
models projected into Go for the worker and into TypeScript for both extensions —
generated, committed and drift-gated on every side.

```
operator ─(Telegram)─▶ bot ────────────────┐
operator ─(local VS Code)─▶ vscode-desktop ┤─REST(surface ①)─▶ controller ─REST(per-env token)─▶ worker (env pod)
MCP client ─▶ mcp-server ──────────────────┘
```

## Layout & build

Mirrors the [`../DockerImages`](../DockerImages) layout — one directory per
deployable. The Python side is a single **uv** workspace; the worker is a standalone
Go module and each extension its own Node project. All eight component images build
**here**, from this repo's own `Jenkinsfile` (controller, worker, vscode-extension,
bot, mcp-server, manual, controller ingress, tunnel-reclaim) — the desktop extension
gets none of its own, riding into the manual image, which publishes it. A ninth image
beside them is no component at all: the stand-in `claude` the worker's suite drives,
built for CI environments to mount. The environment-side images — the dev container and the
toolchain sidecars — are the ones in [`../DockerImages`](../DockerImages). The chart
that deploys the components, with each stage's config, lives in
[`../KubeCoderDeploy`](../KubeCoderDeploy), which Argo CD syncs to both stages
([`docs/operations/deploy-operations.md`](docs/operations/deploy-operations.md)); the
node they run on is provisioned in [`../Ansible`](../Ansible).

The node is taint-dedicated, so **every controller and env pod must opt in** — the
contract each one honours (the `homelab.local/performance=high` toleration and the
storage-anchored placement) is in
[`docs/platform/node-placement.md`](docs/platform/node-placement.md); the manifests
that carry it are in the chart in [`../KubeCoderDeploy`](../KubeCoderDeploy).

## Where to look

- [`CLAUDE.md`](CLAUDE.md) — orchestrator role + the slice workflow (read this first).
- [`docs/`](docs/) — cross-cutting design + conventions; each subproject has its own `docs/`.
- [`docs/api/`](docs/api/) — the two wire contracts (controller REST ①, worker REST ③) and the
  REST conventions they share.
- [`manual/`](manual/) — the user-facing operator manual (served at `/help/`).
- [`../KubeCoderSpecs/README.md`](../KubeCoderSpecs/README.md) — the slice index + folder layout.
- [`../KubeCoderSpecs/slices/`](../KubeCoderSpecs/slices/) — per-slice requirements + acceptance.
- [`../KubeCoderSpecs/decisions.md`](../KubeCoderSpecs/decisions.md) — the decision index.

## Workflow

One-person shop: commit straight to `main` as you go along — small, focused commits,
**no topic branches**. Same in the sibling repos. Pushing and deploying to prd need
the operator's explicit go-ahead; see [`CLAUDE.md`](CLAUDE.md).

## License

KubeCoder is released under the [MIT License](LICENSE).
