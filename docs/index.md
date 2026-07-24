# KubeCoder documentation index

Cross-cutting and system-level documentation for KubeCoder as a whole — the components and how they
fit, the wire surfaces, and conventions that span subprojects. Per-subproject design lives under each
subproject's own `docs/` (start at its `index.md`). This file is a pure fan-out: one line per topic
doc. Read the entry for the area you're working in.

- [documentation-model.md](documentation-model.md) — meta: how this documentation set is organized
  and kept current (layout rules, the thin decision index, who maintains it). Skip for normal changes.

## Architecture (`architecture/`)

- [architecture/topology.md](architecture/topology.md) — the six components, the
  operator→bot→controller→worker call graph (plus the MCP adapter as a second north client of ①), and
  the directional/trust rules (the worker never dials out; the bot never touches k8s/OpenBao/worker).
- [architecture/wire-surfaces.md](architecture/wire-surfaces.md) — the three wire surfaces (①/②/③),
  who serves and consumes each, the shared REST conventions, and why the boundary exists; links out to
  the `api/*.md` contracts.

## Cross-cutting conventions (`conventions/`)

- [conventions/card-overflow-docs.md](conventions/card-overflow-docs.md) — when a Trello card
  exceeds its word limit, park the detail in a card-linked handover doc under
  `../KubeCoderSpecs/handovers/`; the YAML frontmatter format and the card pointer.
- [conventions/change-discipline.md](conventions/change-discipline.md) — clean breaking changes, no
  backwards-compat, no API versioning, no tombstones; deployed as one set.
- [conventions/cross-repo-tasks.md](conventions/cross-repo-tasks.md) — planning and executing slice
  tasks whose change lands in a sibling repo (HelmCharts, DockerImages, Ansible): `project: root`,
  what the runner's branch/gate/diff machinery does not cover, the `<thing>_change.md` artifact, and
  the chart render→load and image static-verification recipes.
- [conventions/env-var-naming.md](conventions/env-var-naming.md) — KubeCoder-owned env vars use a
  single `KUBECODER_` prefix; required upstream names (`GH_TOKEN`, `TZ`, `HOME`, …) are exempt.
- [conventions/grounding-ledger.md](conventions/grounding-ledger.md) — the AI workflow's
  claim→source ledgers: one-line `G-NNN` entry format, greppable anchors, the `grounding_check.py`
  drift checker, and the tiered drift handling (repair → scoped re-ground → operator).
- [conventions/no-database.md](conventions/no-database.md) — no database: env state lives in k8s
  objects labelled `env-id`; the controller reconciles from the cluster, the bot from the controller.
- [conventions/operator-manual.md](conventions/operator-manual.md) — the user-facing manual
  (`manual/`, an MkDocs site at `/help/`): why it is a second scope outside `docs/` and restates
  freely, the `mkdocs build --strict` gate, the generated `llms.txt`/`llms-full.txt` copies, and the
  maintenance rule binding a user-visible change to its manual page.
- [conventions/real-implementation-testing.md](conventions/real-implementation-testing.md) — fake
  only what we don't control: tests use real implementations (tmux, git, our own services) with
  scripted setup/teardown; the availability rule (make it available, don't work around it) and the
  per-subproject migration state.
- [conventions/secrets.md](conventions/secrets.md) — secrets are ESO-backed and projected as named
  env vars; never hand-roll Secrets; the controller has no OpenBao identity.
- [conventions/task-workflow.md](conventions/task-workflow.md) — the slice/task development
  workflow: triage → plan-slice → task runner; folder layout, the verdict contract, bounded loops,
  the escalation ladder.
- [conventions/uv-workspace.md](conventions/uv-workspace.md) — repo layout: one uv workspace
  (contracts + controller + bot), the worker as a standalone Go module, one built image per app.

## Platform & deployment (`platform/`)

- [platform/controller-ingress.md](platform/controller-ingress.md) — the controller pod's three
  containers (ingress 8090 / controller 8080 / manual 8081): one door for every caller, the
  preserved `/help` prefix, the 660s timeout ladder that keeps long `kc project` commands alive, and
  why the manual sidecar has no readiness probe.
- [platform/node-placement.md](platform/node-placement.md) — the srvk8s4 dedicated-node taint +
  tolerations and storage-anchored placement; the bot is unpinned.
- [platform/shared-home.md](platform/shared-home.md) — one shared durable ZFS home for every env pod,
  per-pod overlays, where operator skills live, no CephFS and no history archival.
- [platform/cluster-quirks.md](platform/cluster-quirks.md) — two prd-cluster gotchas that constrain
  pod/image authoring: ImageVolume `subPath` is silently ignored, and `registry:5000` holds only the
  operator's own images (a `cexec` sidecar target must carry its toolchain's declared shell — `bash`
  by default, `sh` for a near-scratch toolchain).
- [platform/samba-work-share.md](platform/samba-work-share.md) — the controller-composed Samba
  `/work` sidecar (D139): env-pod infrastructure, not a catalog service; runs as root; the
  shareProcessNamespace + GH_TOKEN/control-token + smbd-pre-auth-RCE exposure and the LAN-narrow
  mitigation.
- [platform/pod-internal-trust.md](platform/pod-internal-trust.md) — the env pod's internal trust
  model (D136): which container holds the SA token / `KUBECODER_*` tokens / secrets, the pod-wide
  network + PID namespaces that make a loopback bind co-pod-reachable, and the two accepted residuals.

## Operations (`operations/`)

- [operations/deploy-operations.md](operations/deploy-operations.md) — the dev→prd staging pipeline
  (push rolls dev; the gated `Deploy-PRD` promotes prd), stage-derived ZFS dataset naming, and the
  recurring deploy failure modes: config↔chart-value atomicity, the two-repo half-deploy crashloop,
  concurrent-slice dev collisions, and the worker-closure Go regen drift gate. Companion to CLAUDE.md's
  Deploying section.
- [operations/live-verification.md](operations/live-verification.md) — how to prove a change against
  a live KubeCoder instance (dev per-slice, prd for ad-hoc/promotion): the per-instance access matrix,
  the controller-API spine, throwaway-pod image tests, the worker SSE channel, `/zfs` on-disk
  inspection, and the wire-proof≠UX-proof caution.
- [operations/slice-test-plan.md](operations/slice-test-plan.md) — the deploy-verification procedure
  `/run-slice` runs at close-out: why KubeCoder verifies post-push against `kubecoder@dev`, the single
  push gate, the devlock lease that serializes dev occupancy, the fetch/rebase/push/CI/live-test steps,
  and how findings route (fix-in-slice vs defer).

## Maintaining this index

Add a one-line entry when a topic doc is added here, and keep it a pure fan-out — descriptions only,
no prose that belongs in the topic files. When a convention changes, update its topic doc, not this
index. The set is built and swept for staleness per the [documentation model](documentation-model.md).
