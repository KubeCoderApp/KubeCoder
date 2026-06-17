# KubeCoder

A controller that spins up **per-project dev environments** in Kubernetes — repos
cloned into `/work`, credentials as env vars, optional dev data sidecars — then
leaves them idle with a live tmux session running Claude until the operator connects
in (VS Code tunnel → tmux). Work is always operator-initiated; the only input to
"create" is a GitHub reference, and everything else comes from the repo's
`.kubecoder/config.yaml`.

This repo holds the **application code**. Requirements, API contracts, and decisions
live in [`../KubeCoderSpecs`](../KubeCoderSpecs) — that is the source of truth.

## The three apps

- **controller** — headless HTTP control plane; the brain. All k8s orchestration,
  ESO secret projection, the admission gate, history archival, env lifecycle. Env
  state lives in **k8s objects labelled `env-id` — there is no database.**
- **worker** — a small in-pod agent (mapped into a `kube-coder-dev` pod): clone
  repos, set up + resume Claude, run the code-tunnel.
- **bot** — a BotFather-style Telegram menu; a pure adapter that reconciles from the
  controller.

```
operator ─(Telegram)─▶ bot ─REST─▶ controller ─REST(per-env token)─▶ worker (env pod)
```

## Layout & build

Mirrors the [`../DockerImages`](../DockerImages) layout — one directory per app, each
a **uv** project. Images build in `../DockerImages`; the chart that deploys them
(`kubecoder`) lives in [`../HelmCharts`](../HelmCharts); the node they run on is
provisioned in [`../Ansible`](../Ansible).

> **Status:** scaffolding only — no app code yet. The dedicated node (`srvk8s4`) is
> built and verified. **Start from [`HANDOVER.md`](HANDOVER.md)** — it carries the
> as-built node state, the taint contract every KubeCoder pod must honour, and the
> recommended next steps.

## Where to look

- [`HANDOVER.md`](HANDOVER.md) — the build starting point (read this first).
- [`../KubeCoderSpecs/README.md`](../KubeCoderSpecs/README.md) — overview + the MVP cut.
- [`../KubeCoderSpecs/slices/`](../KubeCoderSpecs/slices/) — per-slice requirements + acceptance.
- [`../KubeCoderSpecs/api/`](../KubeCoderSpecs/api/) — the three API contracts.
- [`../KubeCoderSpecs/decisions.md`](../KubeCoderSpecs/decisions.md) — the decision log.

## Workflow

One-person shop: commit straight to `main` as you go along — small, focused commits,
**no topic branches**. Same in the sibling repos.
