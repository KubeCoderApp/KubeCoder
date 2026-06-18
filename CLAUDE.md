# CLAUDE.md

Context for Claude Code working in the **KubeCoder application repo**.

## What this repo is

The app code for KubeCoder — a controller that runs per-project dev environments in
Kubernetes (controller + worker + bot; see [`README.md`](README.md)). The chart that
deploys it is in `/work/HelmCharts`; its images build in `/work/DockerImages`; the
node it runs on is provisioned in `/work/Ansible`.

## Read first

1. **Handovers + transient docs live in
   [`/work/KubeCoderSpecs/handovers/`](../KubeCoderSpecs/handovers/)** — current state, the
   node as-built, the **taint contract**, and the recommended next steps. Read the most recent
   one first (run the storage-rework handover *before* the Phase-3B create-flow handover); the
   original node→apps handover is `HANDOVER.md` there.
2. [`/work/KubeCoderSpecs`](../KubeCoderSpecs) — the **source of truth**: `README.md`
   (overview + MVP cut), `slices/*.md` (requirements + acceptance per slice — *not*
   build plans), `api/*.md` (the three API contracts), `decisions.md` (read before
   overruling anything).

The slices state requirements; turning them into technical design + code is the job.

## Transient documents live in KubeCoderSpecs

**ALL transient working documents — handovers, rework notes, scratch plans, anything that
isn't code or a permanent spec — go in
[`/work/KubeCoderSpecs/handovers/`](../KubeCoderSpecs/handovers/)**, not in this app repo.
Keep `/work/KubeCoder` to code plus its own `README.md` / `CLAUDE.md`. The permanent specs
(slices, api, decisions) stay where they already are under `KubeCoderSpecs`.

## Commit early and often

Small, focused commits with clear messages. **Commit straight to the working branch
(`main`) as you go along — no topic/feature branches.** This is a one-person homelab
shop; there's no one to open a PR against, and a branch just adds a merge step. Same
rule in the sibling repos (KubeCoderSpecs, Ansible, HelmCharts, DockerImages). When
you finish a coherent chunk, commit it before starting the next.

## Conventions

- **uv** for Python. The repo mirrors the `/work/DockerImages` layout — one directory
  per app (`controller/`, `worker/`, `bot/`), each its own uv project. Match the
  DockerImages app structure rather than inventing a new one.
- **No database.** Env state lives in Kubernetes objects labelled `env-id`; the
  controller reconciles from the cluster, and the bot reconciles from the controller.
- **Secrets are ESO-backed** (External Secrets Operator → OpenBao). Never hand-roll
  Secrets; project them as named env vars from the catalog.
- **The controller REST API is the boundary** — force orchestration through that
  clean surface (it yields a better product; decision D043). The worker exposes a
  per-env-token REST surface; there is no worker→controller surface.

## srvk8s4 is taint-dedicated — pods must opt in

The node KubeCoder runs on (`srvk8s4`) carries a `NoSchedule` taint
(`homelab.local/performance=high`; decision D044). **Every controller + env pod must
carry a matching toleration**, and placement comes from the `static-zfs-pv` share's
node-affinity (the chart's storage anchor — D034/D039), not a hand-written
`nodeSelector`. The **bot is unpinned** — no affinity, no toleration. Full detail and
the exact toleration snippet are in
[`../KubeCoderSpecs/handovers/HANDOVER.md`](../KubeCoderSpecs/handovers/HANDOVER.md).

## The operator runs the cluster — not Claude

The operator runs all `poetry run deploy` (HelmCharts), `terraform`, and
`ansible-playbook` invocations against the real homelab. Claude prepares the change,
proposes the exact command, and waits — hand back full output, not "looks good."
Read-only investigation is fine (the `.llmbox` container carries a
`development`-namespace kubeconfig; the SSH key at
`/work/Obsidian/Attachments/id_ed25519_ansible` reads prd cluster state read-only).
Anything that mutates real infra is the operator's keystroke.

## Push notifications

Use `python3 scripts/send_message.py --title "<title>" "<message>"` to send push
notifications to the operator's phone (via Home Assistant's companion-app notifier).
`HA_URL` and `HA_TOKEN` are already projected into the `.llmbox` container, so the
script works as-is — no setup needed.

- **Proactively** send a notification — without being asked — when a task took or is
  expected to take **over 10 minutes**. Notify on completion of the long job, or when
  blocked and needing operator input.
- When the operator says "send me a message", "let me know", or "notify me", they mean
  a push notification via this script.

## When in doubt

The operator prefers clarifying questions over silent assumptions. If a decision has
downstream consequences, ask before acting.
