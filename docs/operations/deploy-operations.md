# Deploy operations — how a change reaches dev and prd

The three paths that move KubeCoder onto the cluster, and the gate in front of all of them.
What differs between the two live instances is [stages.md](stages.md); what CI checks before it
builds anything is [ci-gates.md](ci-gates.md); the failure modes that recur are
[deploy-hazards.md](deploy-hazards.md).

## The gate

**Deploying to prd always requires the operator's explicit green light.** A finished slice, a
green suite, or a validated dev build is *not* that green light: prd advances only through the
manual promotion below, on an unambiguous yes.

**Pushing `main` rolls dev, and the devlock — not a permission ask — is its coordination**
(D179; the lease and its semantics: [slice-test-plan.md](slice-test-plan.md) §1). The run loop
holds the lock itself across its test and doc phases, under which pushing and rolling dev for
verification is pre-authorized; a hand-driven push-and-validate cycle takes the same lock first.
The repos are shared by parallel sessions — never push from a lagging clone
([deploy-hazards.md](deploy-hazards.md)).

Below the push line the orchestrator is free: recreating envs, cycling pods, and reading
pods/logs/events need no per-action confirmation, and the kubeconfigs that reach them are in
[live-verification.md](live-verification.md). Still operator-driven even though no push is involved:
OpenBao/ESO secret changes, and standalone `terraform` / `ansible-playbook` runs.

## Two instances, one branch (D178)

KubeCoder runs `kubecoder@dev` and `kubecoder@prd` off the single `main` branch. A push to `main`
builds `dev-*` images and rolls **dev only**. prd advances solely through the manual
`KubeCoder/Deploy-PRD` job, which promotes an already-validated dev build without rebuilding it.
That makes the green-light rule *structural for the image*: no push builds or promotes a prd image.
It is **not** structural for the chart — a push to `/work/HelmCharts` reconciles every stage of the
release (Path 3), so config, and the controller roll that comes with it, reach prd with no promotion
in sight.

Both instances are reconciled **target-state**, not imperatively. Each deploy resolves the stage's
image tags to digests and applies the committed chart, so a live cluster is a projection of git
rather than of whatever was last applied by hand.

## Path 1 — push to `main` rolls dev

`Jenkinsfile` (job `KubeCoder/Build-Main`) validates, runs its drift gates
([ci-gates.md](ci-gates.md)), builds eight images — `kubecoder-controller`, `-worker`, `-vsix`,
`-claude-shim`, `-bot`, `-mcp`, `-manual`, `-ingress` — each tagged `dev-{build}` **and**
`dev-latest`, then calls `cicd.helmDeploy()` to trigger the HelmCharts target-state pipeline
(`IaC/HelmCharts`). That pipeline resolves `dev-latest` to a digest and rolls `kubecoder@dev`.

`gh` is not installed, so push with a one-shot inline credential helper over `$GH_TOKEN` — the
token the environment's `capabilities.github: rw` projects, and one of the seven names exempt from
the `KUBECODER_` prefix rule ([env-var-naming.md](../conventions/env-var-naming.md)):

```bash
git -c credential.helper= -c credential.helper='!f(){ echo username=x-access-token; echo "password=$GH_TOKEN"; }; f' push origin main
```

Then track the build — never hand-poll Jenkins:

```bash
track_build.py KubeCoder/Build-Main --hash "$(git rev-parse HEAD)"
```

It needs `$JENKINS_TOKEN`, follows the downstream deploy pipeline the build triggers, and takes
`--diagnose` for the failure tail on a red build. The script is **not this repo's** — it is
maintained in the sibling image repo, `/work/DockerImages/kube-coder-dev-local-home/`, and reaches
this environment's `PATH` through the local-home image built there.

## Path 2 — `Deploy-PRD` promotes a dev build to prd

`Jenkinsfile.deploy-prd` (job `KubeCoder/Deploy-PRD`) takes one `source_build` parameter — a
`Build-Main` build number, empty meaning its last successful build. It **rebuilds nothing**:
`crane --insecure tag` retags each of the seven images the chart deploys `dev-{source}` →
`prd-{build}` *and* `prd-latest`, then calls `cicd.helmDeploy()` to reconcile `kubecoder@prd`
against the new `prd-latest` digests. prd therefore runs the exact bits validated on dev. The eighth
image `Build-Main` produces, `kubecoder-claude-shim`, has no promotion stage at all: nothing the
chart deploys mounts it, so it lives on `dev-*` tags alone
([uv-workspace.md](../conventions/uv-workspace.md)).

**Rollback is a re-promotion**, not a chart revert: re-run `Deploy-PRD` against the earlier
`source_build`. All seven tags move together, including the worker, so the controller and the worker
binary stay in agreement. The desktop VS Code extension's published VSIX rides the `-manual` tag, so
promoting or rolling back that image is also what moves the build the operator's own editor will
self-update to from that stage's origin
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). Note what the chart revision does *not* pin: the worker reaches env pods
as `controllerConfig.images.worker: …:prd-latest`, a mutable tag that the deploy's digest
resolution never rewrites — it only rewrites `image:` references interpolated in a pod template
(`resolve_helm_args.get_helm_images`). `images.vsix` floats the same way. The live worker binary is
bound at pull time by that tag, so the chart release history is not a record of which worker is
running. Pull semantics:
[worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md).

Two things this job depends on are not provable from these repos and were verified by the operator
at job creation: `crane` must exist on the `Deploy-PRD` agent, and `cicd.helmDeploy()` called with
no arguments must target the prd stage through the shared library's job context. The parenthetical
that used to sit here — that `crane` is absent from the main build's podTemplate — was checked when
that podTemplate carried a `python` container; `7389ec1` replaced it with the shared library's
`modern-app-dev`, so the current list is kaniko/k8s/modern-app-dev/golang/node and nobody has
re-checked what that image ships.

## Path 3 — a chart or values change in `/work/HelmCharts`

**A chart push is not a harmless config push.** `IaC/HelmCharts` reconciles a release when its chart
sources, its config tree, `terraform-modules/` or `_providers/` changed — and the config-tree test is
**not** per stage, so an edit to one stage's overlay reconciles *every* stage of that release. A
one-line value tweak under `charts/kubecoder/` or under `configs/prd/kubecoder/dev/` alike reaches
*both* stages and costs exactly what an app deploy costs. Per-stage values live in
`configs/prd/kubecoder/{dev,prd}/values.yaml`; the shared Terraform recipe in
`configs/prd/kubecoder/_shared/infrastructure.tf`. What that means for a change that couples a config
key to a controller field is [config-key-rollout.md](config-key-rollout.md).

**Running it by hand is a workstation procedure.** It does not run from a KubeCoder env pod: there
is no `/work/Ansible` checkout for `bao-login.sh` to source, and no docker for `tf-backend.sh` to
start its container with. Attempted there it fails safe rather than half-deploying — with nothing
listening on the state backend, the TF phases fast-fail before `helm upgrade` ever runs.

On the workstation, three things have to be up before the deploy and in the **same** shell as it,
since the exports do not survive across processes: an authenticated OpenBao session, the Terraform
HTTP state backend, and the exported provider credentials.

```bash
cd /work/HelmCharts
export ANSIBLE_VAULT_PASSWORD_FILE=/work/Ansible/ansible/.vault_pass
. /work/Ansible/scripts/bao-login.sh
/work/HelmCharts/scripts/tf-backend.sh &      # terraform-backend-git on 127.0.0.1:6061
. scripts/setup-env.sh prd                    # do NOT pipe these — piping loses the exports
poetry run deploy prd/kubecoder --stage=dev   # omit --stage and you deploy PRD
```

`prd/kubecoder` names the *cluster* and the release, not the stage: the CLI defaults `--stage` to
`prd`, so the bare command rolls production. The three-part form `prd/kubecoder/dev` is equivalent
to `--stage=dev`.

`poetry run deploy` runs `TF infra apply → helm upgrade --install → TF config apply`
(`tools/deploy/deploy_cli/main.py`), so it also applies the chart's Terraform storage anchor.
`setup-env.sh` reads the `HOMELAB_*` / `TF_VAR_*` provider credentials out of OpenBao and pins
`KUBE_CONFIG_PATH`, and it **does not** stop you on a bad result — check its status yourself. Each
credential is exported as it resolves, so a missing leaf is a warning and the shell keeps whatever
did resolve: a partial environment, not a refusal. The kubeconfig is the one exception — if it
cannot be proved to address the requested cluster, `KUBE_CONFIG_PATH` is left unset rather than set
wrong. The script returns non-zero for either fault, but since you *source* it, nothing checks that
status and the next line deploys anyway. The TF phases fast-fail if the state backend is not
listening. Hand back the full deploy output.

## The control plane replaces its pods, never overlaps them (D141)

Every path above ends in a `helm upgrade`, and both the controller and the bot Deployments carry
`strategy: Recreate`: the outgoing pod is terminated in full before its replacement starts. Each
runs `replicas: 1`, so every deploy costs a brief **no-pod window** on each of them. That is the
deliberate trade — both are single writers, and two alive at once is worse than neither:

- **The controller** reconciles the cluster. A second one would watch the same pods, publish its own
  state frames and run its own stuck-env pass, so two writers would race the same delete
  and recreate. Nothing is given up for it either: the pod mounts the stage's RWO ZFS PVC, whose
  local-PV node affinity pins it to one node, so a surge replica could not schedule beside it.
- **The bot** long-polls Telegram, which grants one `getUpdates` lock per token. An overlapping
  replacement starts polling while the outgoing pod still holds the lock, and both take
  `telegram.error.Conflict` until the old one dies.

The **MCP adapter** keeps the default RollingUpdate. It serves inbound only and holds no exclusive
lock, so a momentary second replica races nothing
([deployment.md](../../mcp-server/docs/deployment.md)).

Recreate is also why a controller that cannot boot is an outage rather than a quiet no-op — there is
no old pod left behind it ([deploy-hazards.md](deploy-hazards.md)).

## Every deploy restarts every running env in the stage it rolls

App deploy, promotion and chart-only deploy alike. The chart re-renders the controller pod
template's `deployment` annotation on *every* helm render, so the controller pod always rolls and
always comes up with a new deployment id; it then restarts every running env pod stamped with a
different one. There is no such thing as a config-only deploy that leaves the envs alone.

In-flight Claude sessions die; `work/` on ZFS survives. That cost is deliberate — the
controller↔worker surface carries no backwards compatibility by policy
([change-discipline.md](../conventions/change-discipline.md)), so an env left on the old worker is
broken rather than merely stale. Stopped envs stay stopped and pick the new version up on their
next start. The whole mechanism — the stamp, the roll predicate, the fail-soft fallback — is
[upgrade-roll.md](../../controller/docs/lifecycle/upgrade-roll.md); what happens to an env that
cannot be rolled is [upgrade-roll-failures.md](../../controller/docs/lifecycle/upgrade-roll-failures.md).

## Which Jenkins job builds what

| repo | job |
| --- | --- |
| `/work/KubeCoder` | `KubeCoder/Build-Main`, plus the manual `KubeCoder/Deploy-PRD` |
| `/work/DockerImages` | the root-level `DockerImages` job |
| `/work/HelmCharts` | `IaC/HelmCharts` |

**A `DockerImages` build reaches past its own row.** It triggers `IaC/HelmCharts` twice, by two
independent paths — directly, as the upstream project, and through
`AaC/DockerImages` → `AaC/Architecture` → `IaC/HelmCharts` — and each of those runs walks *every*
release this Jenkins instance manages, `kubecoder@dev` and `kubecoder@prd` among some twenty
others, one stage per release. The stages are no-ops unless a chart's committed source or a
deployed `:latest` digest actually changed, so the usual outcome is two sweeps of empty stage
bodies; what to weigh before pushing DockerImages unattended is that reach, not the images alone.

The `AaC/*` jobs are architecture-model validation, never builds of their own — but
`AaC/DockerImages` heads that second trigger path. Tracking it to confirm an image landed still
watches the wrong job. When Jenkins visibility is unavailable, ask the
registry instead: `curl -s http://registry:5000/v2/<image>/tags/list`.
