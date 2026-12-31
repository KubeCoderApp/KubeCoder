# Deploy operations — how a change reaches dev and prd

The three paths that move KubeCoder onto the cluster, and the gate in front of all of them.
What differs between the two live instances is [stages.md](stages.md); what CI checks before it
builds anything is [ci-gates.md](ci-gates.md); the failure modes that recur are
[deploy-hazards.md](deploy-hazards.md). Argo CD deploys both stages: reading its state, diagnosing a
failed sync and its webhooks are the operator runbook, `/work/Ansible/docs/runbooks/argocd.md`.

## The gate

**Deploying the app to prd always requires the operator's explicit green light.** A finished
slice, a green suite, or a validated dev build is *not* that green light: the app advances on prd
only through the manual promotion below (Path 2), on an unambiguous yes. **A facility image reaches
prd without one**: a DockerImages build of the dev image, a toolchain, a service, samba or the
local-home image is live on prd at prd's next environment start, and nothing gates it (the two
classes, below).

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

## The app reaches prd only through `Promote-PRD` (D178)

KubeCoder runs as two Argo CD Applications on the prd cluster, `kubecoder-dev` and `kubecoder-prd`,
each deploying into the namespace of its own name, both rendered from the chart in KubeCoderDeploy
(`/work/KubeCoderDeploy`): `kubecoder-dev` syncs its `main` branch and `kubecoder-prd` its `prd`
branch. Argo syncs a stage on its own when that branch moves, so a live stage is a projection of git
rather than of whatever was last applied by hand. What runs on the stages falls in two classes, and
they move differently ([pod-composition.md](../../controller/docs/kubernetes/pod-composition.md),
D274):

- **KubeCoder, the app** — the eight images Build-Main pins (controller, bot, mcp, ingress, manual,
  tunnel-reclaim, worker, vsix), the chart and the stage config. It reaches dev with each commit on
  KubeCoderDeploy `main`, and **advances on prd only by running `KubeCoder/Promote-PRD`, which
  promotes a validated commit on KubeCoderDeploy `main`**. No push builds a prd image and no commit
  on `main` reaches prd, so the green light is structural for the whole app: images, chart and
  config alike.
- **The environment facility** — the images an environment is built from: the dev image and the
  two inits that run it, the toolchains, the services, samba, the image builder and the
  local-home volume. The shared `chart/values.yaml` names them for both stages. Those on the registry
  the controller resolves, `registry:5000` (DockerImages' builds, and ArgoCDTools' aac-tools), float
  on their tags, and the controller composes each by the digest it resolves when an environment
  starts. A new build reaches **both stages at the next environment start**, with no promotion, no
  commit and no restart of a running environment. The upstream ones pull as their catalog entry
  declares.
- **The worker and vsix volumes follow the app.** They are mounted into every environment, but they
  are Build-Main's pins, composed as written, and they move only with a Build-Main on dev or a
  promotion on prd.

## Path 1 — push to `main` rolls dev

`Jenkinsfile` (job `KubeCoder/Build-Main`) validates, runs its drift gates
([ci-gates.md](ci-gates.md)), and builds nine images — `kubecoder-controller`, `-worker`, `-vsix`,
`-claude-shim`, `-bot`, `-mcp`, `-manual`, `-ingress`, `-tunnel-reclaim` — each tagged `dev-<n>`
**and** `dev-latest`, `<n>` the build number. Its last stage writes the eight the chart deploys into
KubeCoderDeploy's `main` as one commit, `ci: image pins from KubeCoder/Build-Main #<n>`: `dev-<n>`
into `config/dev/values.yaml`, and `prd-<n>` into `config/prd/values.yaml`, a forward reference to a
tag only a promotion creates. The same commit writes `kubecoderBuild` into both files, the build's
number and the KubeCoder commit it built, and KubeCoderDeploy's `kc project test` loads each
stage's controller config with `load_config` at that commit. Argo syncing that commit to `kubecoder-dev` is what rolls dev:
Build-Main deploys nothing, and neither stage deploys from `dev-latest`. `kubecoder-claude-shim` is
built but never pinned, since nothing the chart deploys mounts it
([uv-workspace.md](../conventions/uv-workspace.md)).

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

It needs `$JENKINS_TOKEN` and takes `--diagnose` for the failure tail on a red build. The script is
**not this repo's** — it is maintained in the sibling image repo,
`/work/DockerImages/kube-coder-dev-local-home/`, and reaches this environment's `PATH` through the
local-home image built there.

**A green build is not a rolled dev, so the tracker waits for the roll.** The build ends at the
pin commit it pushes to KubeCoderDeploy's `main`, and Argo CD rolls that commit to `kubecoder-dev`
afterwards. Once the build is green, `track_build.py` reads the pin line from its console and
follows the commit into Argo CD. It reads the Applications from the Kubernetes API with the
default `~/.kube/config` and asks git only of `/work/KubeCoderDeploy`, which this environment
declares. The pin line names `config/prd/values.yaml` too, but `kubecoder-prd` tracks `prd`, not
`main`, so only `kubecoder-dev` is waited on; prd rolls at promotion (Path 2). The tracker returns
once `kubecoder-dev` is `Synced` at the pin commit or a later one, with no sync running and its
health not `Progressing`. Exit `0` with the summary's `=== Argo CD follow ===` section reporting
`kubecoder-dev` rolled **is** the roll: nothing is left to check by hand. A build whose pins
`main` already carried pushes nothing, and the tracker reports dev's current state without
waiting. Build-Main's `Write image pins` stage prints a handoff line on every green build, so a
summary saying the tracker found none is a pipeline fault to report, not a rolled dev.

Every other stop has an exit status of its own, and the summary's `Result:` line says what to do:

- **`4`, deploy untracked** — the build is green, but a deploy repo it pushed to has no clone in
  `/work`. Run the `git clone` line the summary gives, re-run the same command, and declare the
  repo in `.kubecoder/config.yaml` so the environment's next start clones it.
- **`5`, the roll failed** — the sync of the commit failed, the app carries an error condition
  (`SyncError` …), or it settled `Degraded` or `Missing`. Fix the cause and push again, as for a
  red build.
- **`6`, not rolled by the deadline** — `--roll-timeout` (600 s by default, counted from when Argo
  CD saw the commit) passed before the app rolled. The app's line is what Argo CD reports, not a
  verdict on the workload: its health can sit stale at `Progressing` when a commit renders no
  change and so brings no sync. The diagnosis tells the two apart (below); re-run the command to
  keep waiting.
- **`7`, Argo CD will not roll it on its own** — Argo CD had not seen the commit after
  `--pickup-timeout` (120 s by default; it syncs on push only, so a lost webhook leaves dev stale
  but green), or the app has no automated sync policy. Both are the operator's: a refresh or a
  sync in Argo CD, or the push redelivered from the GitHub repo's Recent Deliveries; then re-run.

On `5` and `6` the tracker writes a diagnosis beside the failing builds' console logs,
`<--log-dir>/argocd_<app>_<sha7>.log` (`/tmp/track_build` by default), and the summary names it:
the sync operation, the conditions, the resources the sync failed, the live resources that are
not healthy with their pods and Warning events, and the `tf-presync-<app>` hook Job's log. On `6`,
an app whose `Argo CD reports:` line has it `Synced` at the commit or a later one with no sync
running, and whose "Resources not healthy" section reads `none: each is healthy`, runs the commit
with only its Argo CD health stale; that section judges the kinds it lists, and a resource it
names is the rollout that is stuck. When apps end differently, `5` wins over `7` and `7` over `6`.
`1` is a red build, with nothing followed; `3` is an operational problem.

## Path 2 — `Promote-PRD` promotes a commit on `main` to prd

`KubeCoder/Promote-PRD` runs KubeCoderDeploy's `Jenkinsfile.promote`, by hand. It promotes the tip
of `main`, or the earlier commit on `main` its `commit` parameter names, in three steps, each run
only once the one before it succeeded: every `prd-<n>` the commit's `config/prd/values.yaml` pins is
created with `crane` from Build-Main's `dev-<n>`, and one that exists is left as it is; `prd`
fast-forwards to the commit; and the annotated tag `release-<m>` goes on the commit, `<m>` the job's
build number. It **rebuilds nothing**, so prd runs the exact bits validated on dev, and it holds no
cluster credential: Argo syncing `prd` to `kubecoder-prd` is the deploy. What it refuses is in
KubeCoderDeploy's `README.md`, "Promotion".

`track_build.py KubeCoder/Promote-PRD --buildnr <m>` follows a promotion as Path 1 follows
Build-Main. Once `prd` names the commit, the job prints `pvginkel/KubeCoderDeploy <sha> pushed to
prd.`, and the tracker waits for `kubecoder-prd`, the Application that tracks `prd`, to roll that
commit, with Path 1's exit statuses. A re-run that only records the release tag prints
`pvginkel/KubeCoderDeploy <sha> already on prd: nothing pushed.` instead, and the tracker reports
`kubecoder-prd`'s current state without waiting. A run that fails at *Recording the release* has
already moved `prd`: it is red, so the tracker follows nothing, and Argo syncs `kubecoder-prd` all
the same.

One promotion carries everything the commit renders for prd — the eight pins, the chart and
`config/prd/values.yaml` — into one sync, so a chart change reaches prd together with the image it
was written for ([config-key-rollout.md](config-key-rollout.md)). The desktop VS Code extension's
published VSIX rides the `-manual` pin, so promoting or rolling back that image is also what moves
the build the operator's own editor self-updates to from that stage's origin
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)).

**Rollback is a `git revert` on `main`, then a promote.** The job has no rollback parameter and never
force-moves `prd`: revert the commit on KubeCoderDeploy `main`, which dev follows by auto-sync, then
promote the revert. Reverting a pin commit moves all eight images back together, the worker
included, so the controller and the worker binary stay in agreement. The emergency lever outside the
job, force-moving `prd` back to an earlier `release-<m>`, is WB-3 on the SOP
[Promote KubeCoder to prd, or roll it back](https://github.com/pvginkel/SOPs/blob/main/sops/kubecoder-promote-prd.md).

The worker and vsix reach env pods at their `prd-<n>` pins in `controllerConfig.images`, composed as
written and never resolved to a digest ([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md)),
so the commit `prd` names records which worker prd's env pods are composed with. How an env pod
pulls each of its images is D274 in
[pod-composition.md](../../controller/docs/kubernetes/pod-composition.md).

## Path 3 — a chart or config change in KubeCoderDeploy

**Chart and config changes land in KubeCoderDeploy, not HelmCharts**: HelmCharts' `charts/kubecoder`
was deleted in `dedddb9`. `chart/` is the chart and `config/<stage>/values.yaml` each stage's values.
`terraform/`, with each stage's inputs in `config/<stage>/terraform.tfvars`, holds the ZFS dataset,
its PV and the repository's webhook, and the chart's PreSync hook applies it before each sync. A
commit on `main` reaches dev when Argo syncs it, and prd only when a promotion carries it. What that
means for a change that couples a config key to a controller field is
[config-key-rollout.md](config-key-rollout.md).

There is no hand-run deploy: a push to `main` deploys dev, and a promotion deploys prd. `main` also
moves with every Build-Main's pin commit, so pull before committing there. The repo's gate,
`kc project test` from its root, renders both stages the way Argo does, asserts on the rendered
objects and plans the Terraform against mocked providers. Loading the rendered controller config
through the controller's own parser is the recipe in
[cross-repo-tasks.md](../conventions/cross-repo-tasks.md).

No build runs on a push to `main`, so the tracker follows the pushed commit into Argo CD itself,
reading neither Jenkins nor `$JENKINS_TOKEN`. Run it from `/work/KubeCoderDeploy` after the push:

```bash
track_build.py --deploy KubeCoderDeploy main "$(git rev-parse HEAD)"
```

It waits on every Application that tracks `main`, which is `kubecoder-dev`, as Path 1 waits on a
pin commit. Exit `0` with the summary's `=== Argo CD follow ===` section reporting
`kubecoder-dev` rolled **is** the roll. Path 1's stops, `4` to `7`, and its diagnosis are this
path's too. Exit `3` is also the mode's two refusals, made before anything is waited on, and the
summary's `Result:` line names which: no Argo CD Application follows the repo and branch, or
`main` at origin does not contain the commit — the push has not landed, or the command named
another commit.

## The control plane replaces its pods, never overlaps them (D141)

A sync that changes a Deployment's pod template replaces its pod, and both the controller and the
bot Deployments carry `strategy: Recreate`: the outgoing pod is terminated in full before its
replacement starts. Each runs `replicas: 1`, so every sync that changes them costs a brief **no-pod
window** on each of them. That is the deliberate trade — both are single writers, and two alive at
once is worse than neither:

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

## Every Build-Main rolls dev's env pods, and every promotion rolls prd's

Because the rendered controller config changes. The controller's deployment id is the checksum of
`controllerConfig` (KubeCoderDeploy's `chart/templates/controller-deployment.yaml`), and the worker
and vsix pins live inside `controllerConfig`, so each new build changes it: the controller comes up
with the new id and restarts every running env pod stamped with a different one, stopping instead
one a scheduled timer run started on an overflow slot
([upgrade-roll.md](../../controller/docs/lifecycle/upgrade-roll.md#a-leased-env-is-stopped-not-rolled)).
Any other commit that changes `controllerConfig` does the same on the stage it reaches, so a
config-only change does not leave the envs alone. A commit that leaves `controllerConfig` untouched
leaves the id as it was. If it rolls the controller all the same, only the envs that hold a secret
changed since they started restart, as at any start of the controller
([secrets.md](../conventions/secrets.md#a-changed-value-reaches-a-running-environment-at-the-controllers-next-start-d312)).
A facility-image build touches no env pod: it lands at each environment's next start (D274).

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
| `/work/KubeCoder` | `KubeCoder/Build-Main` |
| `/work/KubeCoderDeploy` | the hand-run `KubeCoder/Promote-PRD` (`Jenkinsfile.promote`), and `AaC/KubeCoderDeploy` (`Jenkinsfile.architecture`), which publishes prd's architecture from the `prd` branch |
| `/work/DockerImages` | the root-level `DockerImages` job |

No job deploys: Argo CD syncs each stage from its branch. **A `DockerImages` build deploys nothing
either, and still reaches both stages**: an image on the registry the controller resolves is
composed at its new digest by the next environment start on dev and prd alike (D274), while running
environments keep the image they started with.

The `AaC/*` jobs are architecture-model validation, never builds of their own, so tracking one to
confirm an image landed watches the wrong job. When Jenkins visibility is unavailable, ask the
registry instead: `curl -s http://registry:5000/v2/<image>/tags/list`.
