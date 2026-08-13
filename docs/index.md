# KubeCoder documentation index

Cross-cutting and system-level documentation for KubeCoder as a whole — the components and how they
fit, the wire surfaces, the conventions that span subprojects, the platform it runs on, and the
operational procedures. Per-subproject design lives under each subproject's own `docs/` (start at its
`index.md`). This file is a pure fan-out: one line per topic doc. Read the entry for the area you're
working in.

- [documentation-model.md](documentation-model.md) — meta: how this documentation set is organized
  and kept current (layout rules, the thin decision index, who maintains it). Skip for normal changes.

## Architecture (`architecture/`)

- [architecture/topology.md](architecture/topology.md) — the six components, the call graph, and the
  four directional rules: the worker daemon originates nothing (D002), an in-pod client calls surface
  ① for its own env (D101), the daemon's on-disk state is private (D099), the north adapters reach
  everything through ① alone.
- [architecture/wire-surfaces.md](architecture/wire-surfaces.md) — the three wire surfaces (①/②/③)
  split by direction × trust, the bearer on every hop, the shared REST conventions, and the in-pod
  channels that are additions to the worker surface rather than new ones.

`architecture/kubecoder.yaml` is not a topic doc: it is the hand-authored architecture artifact
(component identities, wire surfaces, dependency edges) that `Jenkinsfile.architecture` validates and
archives for the homelab federation. Its `kubecoder-{controller,bot,mcp}` id hints are load-bearing.

## Cross-cutting conventions (`conventions/`)

The development workflow is **vendored back into this repo** for the redesign
(`../KubeCoderSpecs/ai-workflow-redesign/`): the skills in `.claude/commands/`, the agents in
`.claude/agents/`, the scripts in `tools/ai_workflow/`, and the contract docs below. (Its home is
the `dev` plugin, on the `aiworkflow` marketplace — disabled in this environment while the rebuild
runs.)

- [conventions/project-contract.md](conventions/project-contract.md) — the five things a repo must
  provide to be drivable: the manifest, the three `CLAUDE.md` lines, and the host conventions.
- [conventions/preflight.md](conventions/preflight.md) — `preflight.py`: the `--for triage|plan|run`
  profiles each skill runs as step one, and what each exit code means.
- [conventions/plan-loop.md](conventions/plan-loop.md) — `plan_loop.py`: the structural
  write→review round behind `/plan-slice`, and the plan.md / attachments / verification.json
  format it produces.
- [conventions/plan-template.md](conventions/plan-template.md) — the concrete plan.md skeleton
  and verification.json schema: heading rules, the `Target:` line, done-records, the driver's
  `✅ DONE` stamp.
- [conventions/run-loop.md](conventions/run-loop.md) — `run_loop.py`: the phased-plan queue, the
  per-phase dev round, the consult/test/doc ladder, and the generation bar.
- [conventions/runner-state.md](conventions/runner-state.md) — the run loop's run record:
  `state.json`, `bailout.json` and the exit code are the entire interface a `/run-slice` session
  reads.
- [conventions/agent-dispatch.md](conventions/agent-dispatch.md) — how the two scripts spawn
  sessions over `kc session`, which model each role runs on, and the nested-delegation rule.
- [conventions/residual-sweep.md](conventions/residual-sweep.md) — the Solution Known lane:
  cards whose acceptance criteria triage can write from the card text alone batch into a
  generated, planning-free slice via `sweep_slice.py`, executed by the ordinary run loop.

KubeCoder-specific:

- [conventions/cross-repo-tasks.md](conventions/cross-repo-tasks.md) — phases whose `Target:` is
  HelmCharts, DockerImages or Ansible: what the loop's rooting covers there, and the per-repo
  verification recipes that stand in for a manifest gate.
- [conventions/card-overflow-docs.md](conventions/card-overflow-docs.md) — when a Trello card exceeds
  its word limit, park the detail in a handover doc under `../KubeCoderSpecs/handovers/`; the
  frontmatter format and the card pointer.

Code and product conventions:

- [conventions/uv-workspace.md](conventions/uv-workspace.md) — repo layout: the four uv workspace
  members, what sits outside it (the Go worker, the extension, the manual, `tools/`), the root-only
  lint/test config — lint-only, with no formatter over the Python tree (D193) — and the seven images
  CI builds.
- [conventions/change-discipline.md](conventions/change-discipline.md) — clean breaking changes with
  no external consumers: no compat shims, no API versioning, no tombstones; what the external
  surfaces cost instead.
- [conventions/no-database.md](conventions/no-database.md) — env state is the labelled Kubernetes
  objects plus a per-env `metadata.json` on ZFS (D019/D046); how each component rebuilds its view.
- [conventions/secrets.md](conventions/secrets.md) — ESO materialises every secret from OpenBao and
  pods take it **by reference** (D031); the one secret-catalog declaration, and who declares a key
  deciding how it fails (D176).
- [conventions/env-var-naming.md](conventions/env-var-naming.md) — KubeCoder-owned env vars carry the
  single `KUBECODER_` prefix (D106); the seven exempt upstream names and why catalog secrets are not
  among them.
- [conventions/real-implementation-testing.md](conventions/real-implementation-testing.md) — fake only
  what we don't control: real tmux, real git, real services, with scripted setup/teardown, and the
  availability rule that follows.
- [conventions/operator-manual.md](conventions/operator-manual.md) — the user-facing manual
  (`manual/`, MkDocs at `/help/`, D158): why it restates freely, the `--strict` build gate, and the
  rule binding a user-visible change to its manual page.

## Platform & deployment (`platform/`)

- [platform/node-placement.md](platform/node-placement.md) — the `srvk8s4` dedicated-node taint
  (D044), who tolerates what, and why placement anchors on the ZFS PV rather than a `nodeSelector`
  (D039/D050). The taint contract every controller and env pod must honour.
- [platform/controller-ingress.md](platform/controller-ingress.md) — the pod's one nginx front door on
  8090 (D159): the preserved `/help` prefix, the timeout ladder that keeps long `kc project` commands
  alive, and the routing rules.
- [platform/controller-pod-containers.md](platform/controller-pod-containers.md) — the four
  containers in the controller pod, which three sit on the Service path, and the loopback-only
  tunnel-reclaim actuator.
- [platform/shared-home.md](platform/shared-home.md) — one durable ZFS home for every env pod (D061),
  the per-project pool layout (D122), and the three home tiers with what falls through to shared.
- [platform/operator-skills.md](platform/operator-skills.md) — Agent Skills arrive as operator content
  in the shared `~/.claude` tier (D162); KubeCoder ships no delivery seam, and that is the design.
- [platform/pod-internal-trust.md](platform/pod-internal-trust.md) — who inside an env pod is trusted
  with what (D136): why no container holds a Kubernetes credential, the shared network + PID
  namespaces that make a loopback bind co-pod-reachable, a mounted exec socket as a grant, and the
  two accepted residuals.
- [platform/samba-work-share.md](platform/samba-work-share.md) — the controller-composed Samba sidecar
  exposing `/work` only over SMB (D139), its capability bit on the env snapshot (D170), and the
  root + shared-PID exposure the LAN-narrow mitigates.
- [platform/image-builder.md](platform/image-builder.md) — the per-env kaniko build sidecar (D199):
  the chart block plus the manifest `imageBuilder` key that both have to be set, why the builder
  mounts nothing of the environment, the streamed build context that follows from it, and the
  one-build-at-a-time queue.
- [platform/cluster-quirks.md](platform/cluster-quirks.md) — prd-cluster facts that constrain pod
  and manifest authoring: ImageVolume `subPath` is silently ignored, a mount nests inside an
  ImageVolume only where the mountpoint already exists, and `registry:5000` holds only the operator's
  own images.

## Operations (`operations/`)

- [operations/deploy-operations.md](operations/deploy-operations.md) — the three paths that move
  KubeCoder onto the cluster, the devlock coordination on dev, the operator gate on prd, and why the
  control plane replaces its pods rather than overlapping them (D141).
- [operations/stages.md](operations/stages.md) — `kubecoder@dev` vs `kubecoder@prd`: what the derived
  release/namespace and the stage-derived ZFS dataset (D180) actually change, and what they share.
- [operations/ci-gates.md](operations/ci-gates.md) — the five gates `Build-Main` runs before it builds
  any image, plus the two that ride inside the image builds.
- [operations/deploy-hazards.md](operations/deploy-hazards.md) — the five recurring deploy failure
  modes and the one silent no-op, all following from two structural facts: the strict config-key
  coupling in both directions, and the rollout skew window between independently-rolling Deployments.
- [operations/config-key-rollout.md](operations/config-key-rollout.md) — sequencing a coupled
  `controllerConfig` key change across the two repos and the two stages: the add and remove orderings
  a defaulting key allows (D191), what they close, and the residual prd window a required key pays.
- [operations/slice-test-plan.md](operations/slice-test-plan.md) — the run loop's test phase: the
  driver-held devlock (D179), the push-and-validate steps on dev, and the generation bar findings
  route through.
- [operations/slice-doc-plan.md](operations/slice-doc-plan.md) — the run loop's doc phase: one
  diff-based writer over the whole slice, the doc surfaces, the gates, and the second dev roll.
- [operations/live-verification.md](operations/live-verification.md) — the access spine for proving a
  change on a running instance: every cluster command through the `iac` toolchain sidecar, the
  per-instance matrix, the controller-API path, and the wire-proof ≠ UX-proof caution.
- [operations/live-state-reads.md](operations/live-state-reads.md) — the two controller-side reads
  (the ZFS tree, the controller's own read paths) and what each actually proves.
- [operations/live-event-channels.md](operations/live-event-channels.md) — driving the
  worker→controller→bot chain from outside: the worker's SSE stream and speaking MCP to it directly.
- [operations/live-image-checks.md](operations/live-image-checks.md) — proving a worker-binary or
  env-image change, which neither the API nor a chart bump puts in front of a pod on its own.

## Maintaining this index

Add a one-line entry when a topic doc is added here, and keep it a pure fan-out — descriptions only,
no prose that belongs in the topic files. When a convention changes, update its topic doc, not this
index. The set is built and swept for staleness per the [documentation model](documentation-model.md).
