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
  and the HTTPS ports among them.

`architecture/kubecoder.yaml` is not a topic doc: it is the hand-authored architecture artifact
(component identities, wire surfaces, dependency edges) that `Jenkinsfile.architecture` validates
and archives for whoever collects it. Its `kubecoder-{controller,bot,mcp,manual}` and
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
  catalog, KubeCoder's own address and its root certificate, the logs redirect, and the status-code
  summary.
- [api/worker-api.md](api/worker-api.md) — surface ③, the worker REST API: reachability and auth,
  health and status, the code-tunnel, sshd, web editor and https capabilities (the editor's gate, its
  token and the route that reads it; the certificate's route and what an HTTPS port answers), sessions
  and headless sessions, the unauthenticated localhost sub-path, projects, the notifications stream,
  the in-pod MCP server, env name, the status-code summary, and the mounted worker input contract.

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

KubeCoder-specific:

- [conventions/card-overflow-docs.md](conventions/card-overflow-docs.md) — when a tracker issue
  exceeds its word limit, park the detail in a handover doc in the spec repository's `handovers/`;
  the frontmatter format and the card pointer.

Code and product conventions:

- [conventions/uv-workspace.md](conventions/uv-workspace.md) — repo layout: the five uv workspace
  members, what sits outside it (the Go worker, the two VS Code extensions, the manual, `tools/`
  and the repo-root `assets/`),
  the root-only lint/test config — `ruff format` owning layout, gated beside `ruff check` (D240) —
  and the ten images CI builds: nine deployables, two of which bake a subproject's packaged VSIX,
  plus the `claude` shim that is not one.
- [conventions/change-discipline.md](conventions/change-discipline.md) — clean breaking changes with
  no external consumers: no compat shims, no API versioning, no tombstones; the three windows in
  which two halves of a deploy are not one build, and what bounds them; what the external surfaces
  cost instead.
- [conventions/no-database.md](conventions/no-database.md) — env state is the labelled Kubernetes
  objects plus a per-env `metadata.json` on ZFS (D019/D046); how each component rebuilds its view.
- [conventions/secrets.md](conventions/secrets.md) — KubeCoder reads its Secrets by name, its chart makes
  none of them, and pods take a value **by reference** (D031); the catalog beside the control plane's own
  and what may never stand in it, why a test makes its key as it runs, how a rotated value reaches a
  running environment (D312), and who declares a key deciding how it fails (D176).
- [conventions/env-var-naming.md](conventions/env-var-naming.md) — KubeCoder-owned env vars carry the
  single `KUBECODER_` prefix (D106); the seven exempt upstream names, why catalog secrets are not
  among them, the three points that refuse a reserved name, and what sits outside the rule rather
  than exempt from it.
- [conventions/real-implementation-testing.md](conventions/real-implementation-testing.md) — fake only
  what we don't control: real tmux, real git, real services, with scripted setup/teardown, the
  availability rule that follows, the `claude` shim as the external-binary case of it, and the
  standing exceptions, the `code` CLI behind the tunnel and the web editor among them.
- [conventions/operator-manual.md](conventions/operator-manual.md) — the user-facing manual
  (`manual/`, MkDocs at `/help/`, D158): why it restates freely, the `--strict` build gate, the two
  placeholders each instance writes its own names over as it serves the manual (D261) and what that
  forbids a page from naming, and the rule binding a user-visible change to its manual page.
- [conventions/toolchain-scope.md](conventions/toolchain-scope.md) — what a toolchain image contains
  and which caches it declares belong to the repositories that build and declare it (D217): the two
  surfaces the rule binds, why a command example counts as an assertion, and where it stops.

## Platform & deployment (`platform/`)

- [platform/node-placement.md](platform/node-placement.md) — a node dedicated to KubeCoder by a
  taint (D044), who tolerates what, how the controller comes to the node that holds the share
  (D039/D050), and the controller's own node as the environments' where no label is configured (D318).
  The taint contract every controller and env pod must honour.
- [platform/controller-ingress.md](platform/controller-ingress.md) — the pod's one nginx front door on
  8090 (D159): the five locations, the `/help` and `/desktop` prefixes preserved rather than
  stripped, the timeout ladder that keeps long `kc project` commands and held `wait` calls alive,
  and the routing rules.
- [platform/controller-pod-containers.md](platform/controller-pod-containers.md) — the three
  containers on the controller pod's Service path, the loopback-only tunnel-reclaim actuator beside
  them where the VS Code tunnel is on, and the pod's own volume set (the `/zfs` share, the config ConfigMap, the
  CA root a configured `stepCa` requires, the memory-backed `/run/kubecoder` scratch).
- [platform/shared-home.md](platform/shared-home.md) — one durable home for every env pod (D061),
  the per-project layout of the share (D122), the three home tiers with what falls through to
  shared, and the one Claude sign-in every environment shares.
- [platform/operator-skills.md](platform/operator-skills.md) — Agent Skills arrive as operator content
  in the shared `~/.claude` tier (D162); KubeCoder ships no delivery seam, and that is the design.
- [platform/pod-internal-trust.md](platform/pod-internal-trust.md) — who inside an env pod is trusted
  with what (D136): why no container holds a Kubernetes credential, the shared network + PID
  namespaces that make a loopback bind co-pod-reachable, a mounted exec socket as a grant, who reaches
  the web editor with and without its token (D310), why the HTTPS ports open no listener of
  KubeCoder's own, the three accepted residuals, and where a sandboxed headless session's box sits
  against them, with its known ways out.
- [platform/samba-work-share.md](platform/samba-work-share.md) — the controller-composed Samba
  sidecar exposing `/work` only over SMB (D139), its capability bit on the env snapshot (D170), the
  root + shared-PID exposure the LAN-narrow mitigates, and what the chart leans on in its image,
  which this repository builds (D315).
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
- [platform/cluster-quirks.md](platform/cluster-quirks.md) — cluster behaviour that constrains pod
  composition and image layout: an ImageVolume's `subPath` can be silently ignored, and a mount
  nests inside an ImageVolume only where the mountpoint already exists.
- [platform/dependencies.md](platform/dependencies.md) — the runtime dependency inventory scored
  against a single-node k3s deployment: the Required / Optional / Pluggable categories, then the
  cluster, storage, exposure, secrets and external-service tables, what can resolve an environment's
  name, and what is explicitly not a dependency.
- [platform/storage-requirements.md](platform/storage-requirements.md) — the G1–G11 filesystem
  guarantees the share and the shared home rely on, what the product never uses (locks, xattrs,
  hardlinks, free-space checks), the single-node coupling, and the three hazards on the
  PVC-instead-of-hostPath route.
- [platform/image-requirements.md](platform/image-requirements.md) — what KubeCoder requires of the
  images it does not own (D217): the dev container's binaries and their switches (`code` for the
  web editor in every environment among them), the toolchain
  sidecar and local-home contracts, and the two ImageVolume rules — how one must be laid out, and
  that no image may depend on writing into `.local`.

## Operations (`operations/`)

- [operations/ci-gates.md](operations/ci-gates.md) — the gates `Build-Main` runs before it builds
  any image, plus those that ride inside the image builds.
- [operations/slice-test-plan.md](operations/slice-test-plan.md) — the run loop's test phase: the
  driver-held devlock (D179), the scan right before a push, the push-and-validate steps on dev, the
  trial of the public chart on a test VM, and the generation bar findings route through.
- [operations/slice-doc-plan.md](operations/slice-doc-plan.md) — the run loop's doc phase: one
  diff-based writer over the whole slice, the doc surfaces, the deploy repository's and HelmCharts'
  pages among them, the gates, and how the docs go out with the slice's own push.
- [operations/pipeline-dependencies.md](operations/pipeline-dependencies.md) — what building,
  deploying and testing need, kept apart from runtime: the Jenkins chain and its out-of-repo shared
  library, what the deploy repository has to hold, the scan before a push, the pinned toolchains, what
  each of the six test suites needs (no cluster, no network), and the one non-isolated step.
- [operations/k3s-deployment.md](operations/k3s-deployment.md) — the design of the install that
  KubeCoder's own chart makes: the install page that is also the test's script (D321), what is always
  on, off or required with every setting left alone (D320), what k3s brings, and each piece not built
  yet marked inline as a gap; and the sandbox AppArmor profile's text, how a node loads it, and what
  env pods need for a sandboxed headless session's box.

## Maintaining this index

Add a one-line entry when a topic doc is added here, and keep it a pure fan-out — descriptions only,
no prose that belongs in the topic files. When a convention changes, update its topic doc, not this
index. The set is built and swept for staleness per the [documentation model](documentation-model.md).
