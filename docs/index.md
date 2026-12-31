# KubeCoder documentation index

Cross-cutting and system-level documentation for KubeCoder as a whole — the components and how they
fit, the wire surfaces, the conventions that span subprojects, the platform it runs on, and the
operational procedures. Per-subproject design lives under each subproject's own `docs/` (start at its
`index.md`). This file is a pure fan-out: one line per topic doc. Read the entry for the area you're
working in.

- [documentation-model.md](documentation-model.md) — meta: how this documentation set is organized
  and kept current (layout rules, the thin decision index, who maintains it). Skip for normal changes.

## Architecture (`architecture/`)

- [architecture/topology.md](architecture/topology.md) — the eight components, the call graph, and the
  six directional rules: the worker daemon originates nothing (D002), nothing is pushed north and
  the client decides what a human is told (D225), a withheld environment is never rendered as gone
  (D248), an in-pod client calls surface ① for its own env (D101) — and may hold a second, fleet-wide
  credential that is not surface ① at all (D258) — the daemon's on-disk state is private bar the one
  registry read (D099), the
  north adapters reach everything through ① alone.
- [architecture/env-activity.md](architecture/env-activity.md) — an environment's last activity
  (D287): what counts as use and what never does (a restart, a waiting turn, a background-shell
  nudge), and which component samples, records, projects and carries it.
- [architecture/wire-surfaces.md](architecture/wire-surfaces.md) — the two wire surfaces (① and ③)
  split by direction × trust, the bearer on every hop, the shared REST conventions, and the in-pod
  channels that are additions to the worker surface rather than new ones, the web editor's gate
  among them.

`architecture/kubecoder.yaml` is not a topic doc: it is the hand-authored architecture artifact
(component identities, wire surfaces, dependency edges) that `Jenkinsfile.architecture` validates and
archives for the homelab federation. Its `kubecoder-{controller,bot,mcp,manual}` and
`kube-coder-tunnel-reclaim` id hints are load-bearing.

## Wire contracts (`api/`)

The two wire contracts are reference docs, not topic docs — each is the complete, authoritative
statement of one surface — and they live beside the code they bind so a contract correction rides
the implementing phase's own branch
([conventions/change-discipline.md](conventions/change-discipline.md)).

- [api/README.md](api/README.md) — the two surfaces and their stable numbering (② is a gap), and
  the REST conventions both share: no versioning, one bearer per hop, RFC 9457 problem+json with the
  known non-problem answers, idempotency, 202-then-event, the listing envelope, health probes.
- [api/controller-api.md](api/controller-api.md) — surface ①, the controller REST API: the
  `Environment` resource, the environment routes and the opt-in `wait` that holds five of them open
  until the environment is there, the fleet state stream, the worker-proxied
  families behind one gate (code-tunnel, SSH transport, the web editor's token, sessions, project
  runs), the project list
  and an environment's files under `/work`, both answered off the share, repo discovery,
  profiles and capacity, the named-client credential lifecycle, the per-project timers with their
  record and reasons and a run's log, prompt runs and the webhook their outcome is delivered to, the
  catalog, the logs redirect, and the status-code summary.
- [api/worker-api.md](api/worker-api.md) — surface ③, the worker REST API: reachability and
  auth, health and status, the code-tunnel, sshd and web editor capabilities (the editor's gate, its
  token and the route that reads it), sessions and headless sessions,
  the unauthenticated localhost sub-path, projects, the notifications stream, the in-pod MCP
  server, env name, the status-code summary, and the mounted worker input contract.

## Cross-cutting conventions (`conventions/`)

The development workflow is **not in this repo**. It is the `dev` plugin, installed from the
`aiworkflow` marketplace (`pvginkel/AIWorkflow`), and it owns its own contract docs — the phase queue,
the plan template, the two loops, the state record, agent dispatch, preflight, the project contract
and the residual-sweep lane all live in `plugins/dev/docs/` there, and the installed plugin carries
them under `~/.claude/plugins/cache/aiworkflow/dev/<version>/docs/`. Read them at the source; a copy
here would be a second truth that drifts.

What this repo owes the plugin is the **project contract**: the manifest
(`.kubecoder/project.yaml`), the four `CLAUDE.md` lines, and the two project-owned docs two of them
point at — [operations/slice-test-plan.md](operations/slice-test-plan.md) and
[operations/slice-doc-plan.md](operations/slice-doc-plan.md), which the run loop's test and doc
phases execute.

The rebuild that produced the current plugin was carried out in this repo and is recorded in
`../KubeCoderSpecs/ai-workflow-redesign/`.

KubeCoder-specific:

- [conventions/cross-repo-tasks.md](conventions/cross-repo-tasks.md) — phases whose `Target:` is
  KubeCoderDeploy, DockerImages, Ansible or AnsibleSpecs: what the loop's rooting and gating cover
  there, the per-repo verification recipes that stand in for a manifest gate, and what may not be
  committed to a sibling.
- [conventions/card-overflow-docs.md](conventions/card-overflow-docs.md) — when a tracker issue exceeds
  its word limit, park the detail in a handover doc under `../KubeCoderSpecs/handovers/`; the
  frontmatter format and the card pointer.

Code and product conventions:

- [conventions/uv-workspace.md](conventions/uv-workspace.md) — repo layout: the five uv workspace
  members, what sits outside it (the Go worker, the two VS Code extensions, the manual, `tools/`
  and the repo-root `assets/`),
  the root-only lint/test config — `ruff format` owning layout, gated beside `ruff check` (D240) —
  and the nine images CI builds: eight deployables, two of which bake a subproject's packaged VSIX,
  plus the `claude` shim that is not one.
- [conventions/change-discipline.md](conventions/change-discipline.md) — clean breaking changes with
  no external consumers: no compat shims, no API versioning, no tombstones; what the external
  surfaces cost instead.
- [conventions/no-database.md](conventions/no-database.md) — env state is the labelled Kubernetes
  objects plus a per-env `metadata.json` on ZFS (D019/D046); how each component rebuilds its view.
- [conventions/secrets.md](conventions/secrets.md) — ESO materialises every secret from OpenBao and
  pods take it **by reference** (D031); the one secret-catalog declaration, the `clientName:` leaf
  that is a surface-① client credential, how a rotated value reaches a running environment (D312), and
  who declares a key deciding how it fails (D176).
- [conventions/env-var-naming.md](conventions/env-var-naming.md) — KubeCoder-owned env vars carry the
  single `KUBECODER_` prefix (D106); the seven exempt upstream names, why catalog secrets are not
  among them, the three points that refuse a reserved name, and what sits outside the rule rather
  than exempt from it.
- [conventions/real-implementation-testing.md](conventions/real-implementation-testing.md) — fake only
  what we don't control: real tmux, real git, real services, with scripted setup/teardown, the
  availability rule that follows, the `claude` shim as the external-binary case of it, and the
  standing exceptions, the `code` CLI behind the tunnel and the web editor among them.
- [conventions/operator-manual.md](conventions/operator-manual.md) — the user-facing manual
  (`manual/`, MkDocs at `/help/`, D158): why it restates freely, the `--strict` build gate, the
  sentinel origin the image stamps per instance at container start (D261) and what that forbids a
  page from naming, and the rule binding a user-visible change to its manual page.
- [conventions/toolchain-scope.md](conventions/toolchain-scope.md) — what a toolchain image contains
  and which caches it declares belong to DockerImages and KubeCoderDeploy (D217): the two surfaces
  the rule binds, why a command example counts as an assertion, and where it stops.

## Platform & deployment (`platform/`)

- [platform/node-placement.md](platform/node-placement.md) — the `srvk8s4` dedicated-node taint
  (D044), who tolerates what, and why placement anchors on the ZFS PV rather than a `nodeSelector`
  (D039/D050). The taint contract every controller and env pod must honour.
- [platform/controller-ingress.md](platform/controller-ingress.md) — the pod's one nginx front door on
  8090 (D159): the five locations, the `/help` and `/desktop` prefixes preserved rather than
  stripped, the timeout ladder that keeps long `kc project` commands and held `wait` calls alive,
  and the routing rules.
- [platform/controller-pod-containers.md](platform/controller-pod-containers.md) — the four
  containers in the controller pod, which three sit on the Service path, the loopback-only
  tunnel-reclaim actuator, and the pod's own volume set (the `/zfs` share, the config ConfigMap, the
  CA root a configured `stepCa` requires, the memory-backed `/run/kubecoder` scratch).
- [platform/shared-home.md](platform/shared-home.md) — one durable ZFS home for every env pod (D061),
  the per-project pool layout (D122), and the three home tiers with what falls through to shared.
- [platform/operator-skills.md](platform/operator-skills.md) — Agent Skills arrive as operator content
  in the shared `~/.claude` tier (D162); KubeCoder ships no delivery seam, and that is the design.
- [platform/pod-internal-trust.md](platform/pod-internal-trust.md) — who inside an env pod is trusted
  with what (D136): why no container holds a Kubernetes credential, the shared network + PID
  namespaces that make a loopback bind co-pod-reachable, a mounted exec socket as a grant, who
  reaches the web editor with and without its token (D310), the three accepted residuals, and where a sandboxed headless session's box sits against them, with its
  known ways out.
- [platform/samba-work-share.md](platform/samba-work-share.md) — the controller-composed Samba sidecar
  exposing `/work` only over SMB (D139), its capability bit on the env snapshot (D170), and the
  root + shared-PID exposure the LAN-narrow mitigates.
- [platform/ssh-transport.md](platform/ssh-transport.md) — the in-pod sshd as a whole: the
  one deployment-wide switch, port 22 on the env's own Service and the port-less-env consequence it
  shares with samba, what an SSH login is — the env's own user — with the three things that bound
  it, and what host authenticity costs when the certificate is missing versus when it has lapsed.
- [platform/image-builder.md](platform/image-builder.md) — the per-env kaniko build sidecar (D199):
  the chart block plus the manifest `imageBuilder` key that both have to be set, the warning an env
  carries when it asked and the deployment cannot provide, why the builder mounts nothing of the
  environment, the streamed build context that follows from it, and the one-build-at-a-time queue.
- [platform/fleet-admin.md](platform/fleet-admin.md) — the `fleetAdmin` capability (D258): the
  controller-Deployment variables plus the manifest key that both have to be set, why the deployment
  half is an env var rather than a `controllerConfig` key, the per-pod `--mcp-config` registration
  both launchers pass and the two ways a headless session gives it up, why the bearer rather than the route is what an ungranted env lacks, and the
  drive contract a granted pod holds: the waits and their two levels, the registration's 65-minute
  call timeout, when a long call is handed back and when it is not, and the restart recipe.
- [platform/cluster-quirks.md](platform/cluster-quirks.md) — prd-cluster facts that constrain pod
  and manifest authoring: ImageVolume `subPath` is silently ignored, a mount nests inside an
  ImageVolume only where the mountpoint already exists, and `registry:5000` holds only the operator's
  own images.
- [platform/dependencies.md](platform/dependencies.md) — the runtime dependency inventory scored
  against a single-node k3s deployment: the Required / Optional / Pluggable categories and the
  homelab-bound flag, then the cluster, storage, exposure, secrets and external-service tables, the
  undecided DNS question, and what is explicitly not a dependency.
- [platform/storage-requirements.md](platform/storage-requirements.md) — the G1–G11 filesystem
  guarantees the share and the shared home rely on, what the product never uses (locks, xattrs,
  hardlinks, free-space checks), the single-node coupling, and the three hazards on the
  PVC-instead-of-hostPath route.
- [platform/image-requirements.md](platform/image-requirements.md) — what KubeCoder requires of the
  images it does not own (D217): the dev container's binaries and their switches (`code` for the
  web editor in every environment among them), the toolchain
  sidecar and local-home contracts, and the two ImageVolume rules — how one must be laid out, and
  that no image may depend on writing into `.local`.
- [platform/homelab-implementation.md](platform/homelab-implementation.md) — what the operator's
  estate plugs into each pluggable slot and where each is configured, plus the five places the
  product still hard-codes it. One implementation, not a requirement.

## Operations (`operations/`)

- [operations/deploy-operations.md](operations/deploy-operations.md) — the three paths that move
  KubeCoder onto the cluster, the devlock coordination on dev, the operator gate on prd, and why the
  control plane replaces its pods rather than overlapping them (D141).
- [operations/stages.md](operations/stages.md) — `kubecoder@dev` vs `kubecoder@prd`: the Argo CD
  Application and branch each syncs, what the stage-derived ZFS dataset (D180) actually changes, and
  what they share.
- [operations/ci-gates.md](operations/ci-gates.md) — the gates `Build-Main` runs before it builds any
  image, plus the two that ride inside the image builds.
- [operations/deploy-hazards.md](operations/deploy-hazards.md) — the five recurring deploy failure
  modes and the one change that does not stick: the strict config-key coupling in both directions,
  the rollout skew window between independently-rolling Deployments, the half-landed pair of app
  code and a chart edit that needs newer image content (a probe path, a flag), a defaulting key a
  guard still refuses, concurrent sessions on dev, and a hand edit the next sync undoes.
- [operations/config-key-rollout.md](operations/config-key-rollout.md) — sequencing a coupled
  `controllerConfig` key change across the two repos and the two stages: the add and remove orderings
  a defaulting key allows (D191), what they close and what they leave to the value's own
  validation, and the residual dev window a required key pays.
- [operations/slice-test-plan.md](operations/slice-test-plan.md) — the run loop's test phase: the
  driver-held devlock (D179), the push-and-validate steps on dev, and the generation bar findings
  route through.
- [operations/slice-doc-plan.md](operations/slice-doc-plan.md) — the run loop's doc phase: one
  diff-based writer over the whole slice, the doc surfaces, the gates, and the second dev roll.
- [operations/live-verification.md](operations/live-verification.md) — the access spine for proving a
  change on a running instance: every cluster command through the `iac` toolchain sidecar, the
  per-instance matrix, the controller-API path, proving an optional `controllerConfig` key on dev
  through git, and the wire-proof ≠ UX-proof caution.
- [operations/cluster-identity-remint.md](operations/cluster-identity-remint.md) — restoring the
  hand-made ServiceAccounts, bindings and non-expiring tokens the fleet's `kubectl` rests on after a
  cluster rebuild or a deletion: both clusters, their differing shapes, `kubecoder-ro`'s read role
  from the `kubecoder-ro-read.yaml` manifest beside it — everything but Secrets and the exec, attach,
  portforward and proxy subresources — and applying it to a running cluster, the three kubeconfigs
  and the two catalog leaves.
- [operations/live-state-reads.md](operations/live-state-reads.md) — the two controller-side reads
  (the ZFS tree, the controller's own read paths) and what each actually proves.
- [operations/live-event-channels.md](operations/live-event-channels.md) — driving the
  worker→controller→bot chain from outside: the worker's notifications stream, the controller's
  pushed environment state per env and fleet-wide (and whose notification cursor a borrowed
  credential moves), and speaking MCP to it directly.
- [operations/live-image-checks.md](operations/live-image-checks.md) — proving a worker-binary or
  env-image change, which neither the API nor a chart bump puts in front of a pod on its own.
- [operations/pipeline-dependencies.md](operations/pipeline-dependencies.md) — what building,
  deploying and testing need, kept apart from runtime: the Jenkins chain and its out-of-repo shared
  library, the promotion and Argo CD's sync, the pinned toolchains, what each of the six test
  suites needs (no cluster, no network), and the one non-isolated step.
- [operations/k3s-deployment.md](operations/k3s-deployment.md) — the setup guide for a fresh
  single-node k3s VM, written as the target shape with every not-yet-built piece marked inline as a
  gap; its optional-pieces step carries the sandbox AppArmor profile's text, how a node loads it,
  and what env pods need for a sandboxed headless session's box.

## Maintaining this index

Add a one-line entry when a topic doc is added here, and keep it a pure fan-out — descriptions only,
no prose that belongs in the topic files. When a convention changes, update its topic doc, not this
index. The set is built and swept for staleness per the [documentation model](documentation-model.md).
