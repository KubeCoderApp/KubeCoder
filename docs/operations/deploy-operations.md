# dev → prd deploy operations & hazards

How KubeCoder deploys, and the failure modes that recur. **Pushing to a remote and deploying to
prd ALWAYS require the operator's explicit green light** (root `CLAUDE.md` carries that hard
rule); everything below happens only after it.

KubeCoder runs **two live instances** off one `main` branch. A push to `main` builds `dev-*`
images and rolls **`kubecoder@dev`** (namespace `kubecoder-dev`). **prd never moves on a push** — it
rolls only through the gated, manual **`Deploy-PRD`** Jenkins job, which promotes an already-validated
dev build without rebuilding. This makes the "prd needs a green light" rule *structural* rather than
honour-system: there is no push path that reaches prd (D178).

## Per-stage storage — the ZFS dataset name is stage-derived

The two instances get **separate** durable storage from the one chart. The HelmCharts
`_shared/infrastructure.tf` derives the ZFS dataset name from the stage —
`dataset = var.stage == "prd" ? "kubecoder" : "kubecoder-${var.stage}"`, with `quota`/`size` likewise
per stage (prd `80G`/`80Gi`; every other stage `20G`/`20Gi`) — so `kubecoder@dev` gets its own
`zpool5/kubecoder-dev` dataset while **prd keeps the bare `kubecoder` name** (D180). Preserving prd's
name is load-bearing: renaming the live dataset would trip the `static-zfs-pv` module's
`prevent_destroy` guard (`terraform-modules/static-zfs-pv/main.tf`). The controller's host path is the
node-path twin of that name and follows the same split — dev sets
`controllerConfig.storage.zfsHostPath: /zpool5/kubecoder-dev` (the chart default `/zpool5/kubecoder`
stays prd's) — and the two **must stay in sync**. Every durable TF name derives from the stage, so a
third stage would get its own dataset with no further change.

## The deploy paths (the happy path)

**App changes — push builds `dev-*` and rolls dev.** Commit and push
`origin/main`; CI (`Jenkinsfile`) runs validate (`uv sync` + ruff + pytest) → the contracts drift
gate → builds the six app images, each tagged **`dev-{build}` + `dev-latest`** → triggers the
HelmCharts **target-state** pipeline (`cicd.helmDeploy()`), which resolves `dev-latest` to a digest and
rolls `kubecoder@dev` to it — and with it **every running dev env** (see "A deploy restarts every
running env" below). prd is untouched. Push mechanics: `gh` is not installed, so supply `$GIT_TOKEN`
via a one-shot inline helper —
`git -c credential.helper= -c credential.helper='!f(){ echo username=x-access-token; echo "password=$GIT_TOKEN"; }; f' push origin main`.
Track the build with `tools/ai_workflow/track_build.py` (never hand-poll Jenkins).

**Which Jenkins job builds what.** This repo → `KubeCoder/Build-Main`; `/work/DockerImages` → the
root-level `DockerImages` job; `/work/HelmCharts` → `IaC/HelmCharts`. The `AaC/*` jobs are
architecture validation, never builds — tracking `AaC/DockerImages` to verify an image build
watches the wrong job (measured mistake, slice 105). When unsure whether an image landed, verify
via the registry instead: `curl -s http://registry:5000/v2/<image>/tags/list`.

**Promotion to prd — the gated `Deploy-PRD` job.** prd is advanced only by running the manual
`KubeCoder/Deploy-PRD` job (`Jenkinsfile.deploy-prd`). It takes a `source_build` parameter (a dev build
number; empty = last successful `KubeCoder/Build-Main` build), **rebuilds nothing**, and `crane`-retags
each of the six images `dev-{source}` → `prd-{build}` **and** `prd-latest`, then calls
`cicd.helmDeploy()` — which resolves `prd-latest` to a digest and rolls `kubecoder@prd`. Promotion
therefore ships the *exact bits* validated on dev; rollback = re-run `Deploy-PRD` against an earlier
`source_build`. Two things this job leans on are **not** provable from the KubeCoder/HelmCharts repos
and are verified by the operator at job creation (they mirror DesignAssistant's working promotion job):
`crane` must be present on the Deploy-PRD agent (it is *not* in the main-build podTemplate, which
carries only kaniko/k8s/python/golang/node), and `cicd.helmDeploy()` (called with no args) must target
the prd stage through the shared library's job context.

**Chart changes (`/work/HelmCharts`).** **Not a harmless config push: it reconciles every stage to
committed state and rolls each affected controller pod and, with it, every running env in that stage** —
every in-flight Claude session there dies (see "A deploy restarts every running env" below). A one-line
value tweak costs exactly as much as an app deploy. Edit the chart under `charts/kubecoder/`
(per-stage values under `configs/prd/kubecoder/dev/` and `configs/prd/kubecoder/prd/`); then, in
**one** shell (the env doesn't persist across Bash calls):

```bash
export ANSIBLE_VAULT_PASSWORD_FILE=/work/Ansible/ansible/.vault_pass
. /work/Ansible/scripts/bao-login.sh        # logs into OpenBao (read-only use here)
. scripts/setup-env.sh prd                  # do NOT pipe these — piping loses the exports
poetry run deploy prd/kubecoder
```

This also applies the chart's terraform-backed storage anchor. Hand back the full deploy output. No CA
setup is needed for any of it: the env image trusts the homelab step-ca root (baked into
`kube-coder-dev-base`, Trello #205), so `bao`, `curl`, git, Claude and Python reach `https://` homelab
services out of the box — if you hit a certificate error here, the pod is running a pre-#205 image
rather than needing `SSL_CERT_FILE`/`BAO_CACERT` set by hand.

**Inspecting the cluster.** `~/.kube/config-prd` is full prd admin; the `development`-namespace
kubeconfig at `/home/ubuntu/claude-kubeconfig.yaml` (context `claude-code`) is writable in that
namespace. Below-a-push cluster actions (recreate envs, inspect pods/logs/events) are free to take
while debugging. The SSH key at `/work/Obsidian/Attachments/id_ed25519_ansible` reads prd cluster
state read-only. Still operator-driven: OpenBao/ESO secret changes and standalone terraform /
ansible-playbook runs — prepare, propose the exact command, wait.

## A deploy restarts every running env

**Every deploy restarts every *running* environment in the stage it rolls — app deploy or chart-only
deploy alike.** That is a hard rule, not a side effect. The controller↔worker surface carries no
backwards compatibility by policy ([change discipline](../conventions/change-discipline.md)), so an env
left on the old worker while the controller moves on is **broken**, not merely stale — rolling it is the
only correct outcome.

**The trigger is any helm render, not a new image.** The controller's deploy stamp is re-rendered on
*every* render (below), so it moves whether or not an app image changed. Every deploy path rolls it: a
push (rolling dev), a `Deploy-PRD` promotion (rolling prd), **and** a chart-only / values-only
`poetry run deploy prd/kubecoder`. There is no such thing as a config-only push that leaves the envs
alone.

What a deploy does:

- The chart stamps the controller's **pod template** with a `deployment` annotation that is
  re-rendered on every helm render (`charts/kubecoder/templates/controller-deployment.yaml` in
  `/work/HelmCharts`), so every deploy rolls the controller pod and hands it a fresh id. The
  controller reads that annotation back off its own pod through the Downward API env var
  `KUBECODER_DEPLOYMENT_ID`, and stamps the same id onto every env pod it creates.
- At boot it compares its own id against the id stamped on each **running** env pod, and restarts
  every env whose id differs or is missing — the pod-recreate path, driven through the normal
  `stop`→`start` ops. That comparison is the whole trigger.
- **Stopped envs stay stopped**, and pick the new version up on their next start.
- A controller **crash-restart or OOM-kill keeps the same pod**, hence the same id, so it rolls
  **nothing** — a crash-looping controller never amplifies into repeated mass env restarts. A second
  boot on the same deploy is likewise a no-op: the stamps already match.

**A roll kills whatever is running inside the env** — in-flight Claude sessions die; `work/` on ZFS
survives. That cost is accepted; it buys the guarantee that no env ever runs a stale worker.

**A roll that cannot complete leaves the env down and loud, never up and stale.** A pod that refuses to
delete is force-killed; an env the roll cannot bring back (e.g. a lowered `maxEnvironments` refusing
the restart) is driven to `error` and fires the usual `environment.error` notification. Worst case is
an env that is down and reported — never one quietly running the old worker. The mechanism (the stamp,
the compare, the predicate, the failure paths) lives in
[`controller/docs/lifecycle/upgrade-roll.md`](../../controller/docs/lifecycle/upgrade-roll.md).

**This chart↔controller coupling is fail-soft** — deliberately unlike the strict config-field
coupling below. The id comes from a *pod annotation*, so a dropped or renamed annotation resolves to
the **empty string** rather than failing pod admission. A controller that finds the id absent or
blank falls back to a **per-process id**, which makes every controller start look like a new
deployment: it rolls **every** env on **every** start. Wasteful, and loudly logged — but never
stale. The coupling can degrade into over-rolling; it cannot silently degrade into a missed roll.

## The hazards

Two facts frame everything below:

- **The controller reads its config once, at startup.** `load_config` runs in
  `controller/src/kubecoder_controller/main.py`; there is no file watcher and no hot-reload. A
  ConfigMap change takes effect only when the pod restarts.
- **The rollout is target-state, not imperative — for both stages.** A push builds images and fires
  `cicd.helmDeploy()` (Jenkinsfile, stage *Deploy Helm charts*), which drives the HelmCharts pipeline
  to reconcile **`kubecoder@dev`** to the **committed** chart with **digest-pinned** images; a
  `Deploy-PRD` promotion does the same for **`kubecoder@prd`** after the `crane` retag. Each live
  cluster is a projection of git, not of whatever was last applied by hand.

## A required config field and its chart value are one atomic unit

The controller's config models derive from `ConfigModel`, which sets `extra="forbid"`
(`controller/src/kubecoder_controller/config.py`). That makes the coupling between a config
*field* and the chart *value* that supplies it **two-sided and strict**:

- New controller image + old ConfigMap (a newly-required field missing) → pydantic rejects the
  *missing* field → the controller refuses to start.
- Old controller image + new ConfigMap (an unknown key present) → pydantic rejects the *extra*
  field → the controller refuses to start.

Removing a field is the same hazard in reverse: the old image still sends the key the new model
no longer allows. So **a field and its chart value must land in one `helm upgrade`** — you cannot
stage them across two deploys.

The chart wires the coupling tightly on purpose. `controllerConfig` renders into the ConfigMap
(`charts/kubecoder/templates/controller-config.yaml`, mounted at `/etc/kubecoder/controller.yaml`),
and the controller Deployment carries
`checksum/config: {{ .Values.controllerConfig | toYaml | sha256sum }}`
(`charts/kubecoder/templates/controller-deployment.yaml`). Any `controllerConfig` change rolls the
Deployment — which means the new pod re-parses the config against whatever image it happens to be
running. Get the pairing wrong and that fresh pod crashloops on parse. Because `controllerConfig` is
declared per stage, a field/value pair must land in **both** the dev and prd overlays (or the chart
default they share) so neither stage is left half-coupled.

## A controller rollback does not roll the worker binary back (Triage #219)

`cexec` and the worker daemon ship in the read-only worker **ImageVolume** (D121), whose chart
reference is a mutable, un-pinned `registry:5000/kubecoder-worker` tag — `:latest` in
`charts/kubecoder/values.yaml`, overridden per stage to `:dev-latest`/`:prd-latest` by the deploy
overlay (`configs/prd/kubecoder/{dev,prd}/values.yaml`). It rides in the `controllerConfig` document — the image half D145's
version pinning does not yet cover and that the deploy pipeline's digest resolution does not reach (it
resolves only the template-interpolated controller/bot `image:` references, not the `controllerConfig`
block). The binary a pod runs is therefore bound at **pull** time — card 304 set `pullPolicy: Always`
on the ImageVolume so a recreate genuinely re-pulls the current tag; before that, the non-`latest`
stage tag resolved `IfNotPresent` and a recreate re-used the node's cached layer — not by the chart
revision or the `source_build` a `Deploy-PRD` promotion pins — so **rolling the controller back to an earlier build
does not roll the worker binary back with it.**

This first bites with the slice-088 platform block (D181,
[pod-composition.md](../../controller/docs/kubernetes/pod-composition.md)). A controller rolled back to
before the block composes tool sidecars **without** it, while the worker ImageVolume already holds the
post-088 `cexec` that has dropped its `KUBECODER_*` env mirror — so a tool sidecar ends up with **no
`KUBECODER_*` at all**: the controller no longer projects the block and `cexec` no longer mirrors it.
The forward direction self-heals (a pod lacking the block trips a `tools` fingerprint delta, and the
next sync restarts it into a pod that has it — D181); the rollback direction does not.

**Accepted and documented, not fixed here** (operator ruling). A controller/worker version-agreement
guarantee waits on the estate-wide move to Argo CD with version-based image pinning (D145); until then
this is a known residual, tracked as **Triage #219** (Later).

## The two repos deploy independently — half-deploys crashloop, then self-heal

App code lives here; the chart lives in `/work/HelmCharts`. They have **separate deploy triggers**:
pushing KubeCoder builds a new image and rolls dev to it; pushing HelmCharts reconciles the stages to
the committed chart (with the current `dev-latest` / `prd-latest` digests). When a change spans both
repos, whichever lands first carries only one half of a coupled pair, and the controller crashloops
until the second half arrives.

This is **not an outage**. The controller runs `replicas: 1` under a default RollingUpdate: the old
pod keeps serving until a new pod goes Ready, and the crashlooping new pod never does. The cost is
cosmetic — the first (half) deploy's `deploy wait` times out and paints that Jenkins build red.

**Playbook:** push **KubeCoder first** (it builds the new image and moves `dev-latest`), then push
**HelmCharts** — its deploy resolves the *new* `dev-latest` digest against the *new* chart value and
heals atomically. The HelmCharts job serializes (`disableConcurrentBuilds`) and can queue behind
the shared IaC lock, so the heal deploy may sit for minutes; that is queueing, not a hang.
**Verify the heal:** the new controller ReplicaSet pod is `1/1 Running`, and the live
`kubecoder-controller-config` ConfigMap in `kubecoder-dev` contains the new field. (The same pairing
reaches prd only when a later `Deploy-PRD` promotes a build that carries both halves.)

## Concurrent slice sessions share dev — the devlock serializes them

Several `/run-slice` sessions run in parallel against the same `main` and the same `kubecoder@dev`
instance. Because the rollout is target-state and digest-pinned, **a push from a slice whose code is
behind `main` can silently revert another slice's live dev change**: it rolls an image built from `main`
(which lacks the other slice's config support) against a ConfigMap that already carries the other
slice's fields — and the pod crashloops on config it cannot parse. Push no longer touches prd, so this
hazard is confined to dev.

The crash is **masked, then delayed**, because config is read only at startup. A pod that started
*before* the ConfigMap gained the new fields keeps serving on stale in-memory config — `0` restarts,
`/healthz` 200 — so the deploy looks clean. It crashloops only when that pod *restarts* into the new
config. Do not trust "0 restarts, serving 200s" immediately after a deploy if a concurrent slice may
have touched the ConfigMap.

**This is what the devlock is for.** A session validating on dev holds
`KubeCoderSpecs/scripts/devlock.sh` for its whole push → dev-deploy → validate cycle, so only one
session occupies `kubecoder@dev` at a time (the convention and its mechanics live in
[`slice-test-plan.md`](slice-test-plan.md)). Even under the lease, **fetch and rebase onto
`origin/main` before pushing** so the image you ship is a superset of what is already live.

**Fix a revert if it happens:** do **not** ship a `main` build that lacks the other slice's
already-deployed config support, and do not revert the other slice's config to make the older code
valid (that throws away its live verification). Instead **rebase the lagging slice onto `main` and ship
one combined build** that is a superset of both. Diverging contracts make this mandatory: if each slice
changed a different contract enum, neither image is a clean superset and they cannot co-exist on dev
until both are on `main`.

## Worker-closure contract changes need a Go regen before the push

`packages/kubecoder-contracts` is the Python source of truth; the worker's Go contracts
(`worker/internal/contracts/contracts.schema.json` + `contracts_gen.go`) are a **derived
projection** of it (D067). The Jenkinsfile *Contracts drift gate* re-emits that projection
(`tools.contracts_codegen` → `go-jsonschema`), then `git add -A -- worker/internal/contracts` +
`git diff --cached --exit-code`. **Any uncommitted drift fails the build before any image is built**,
and the Python suite + ruff do not catch it — the gate is a CI-only Go regeneration step.

**Only the Go codegen closure trips the gate, not every contract change.** The projection is scoped
to `ROOT_MODELS` in `tools/contracts_codegen/__main__.py` — the worker REST/input/SSE root models —
plus `ProblemType`, which is merged in separately. So:

- **In closure (regen required):** adding a `ProblemType` slug, or changing any worker-projected
  shared model.
- **Out of closure (no regen):** the controller↔bot **event** and REST types — `EventType`,
  `EventEnvelope`, `Environment`, `EnvStatus`, `PortType` (all in `kubecoder_contracts/events.py`
  and `environment.py`). These are not in `ROOT_MODELS`; adding values there produces zero Go diff.

The controller dev agent works in the `controller/` scope and will not run the Go codegen, so **after
any worker-shared contracts change the orchestrator must regenerate and commit the Go contracts
before pushing** — reproduce the gate locally first (regen → `go-jsonschema` → `gofmt -l` empty →
`go vet`/`go test` → staged `git diff` clean) so the push does not bounce off CI.

## A local `poetry run deploy` is transient — the pipeline reverts it

Because each stage is reconciled to committed HelmCharts, **an unpushed local `poetry run deploy` from
`/work/HelmCharts` is temporary.** The next target-state run — e.g. triggered by any
`registry:5000/kubecoder-*` image build — reconciles the cluster back to the committed chart and
re-pins images to their git-resolved digests, overwriting a hand-applied tag and any local-only
chart edit. To make a chart change durable it must be **committed and pushed** so the committed state
carries it. (Pushing HelmCharts is itself a deploy trigger, so it is gated exactly like any push.)

## Sandbox deploy mechanics: helm directly, and the SSA field-manager fix

CLAUDE.md's canonical operator command is `poetry run deploy prd/kubecoder`, which runs
`TF infra apply → helm upgrade --install → TF config` (`tools/deploy/deploy_cli/main.py`) and thereby
also applies the chart's terraform-backed storage anchor. Two operational notes for running it from the
sandbox:

- **The sandbox cannot run the terraform stage.** `scripts/setup-env.sh` does not export the homelab TF
  provider credentials in the sandbox, so the TF step fails before helm is reached. The storage anchor
  is idempotent and already applied, so the workaround is to invoke **`helm upgrade`** directly with
  the resolved image digests and the stage's values file, skipping TF. (This is a sandbox-only
  substitution for the `poetry run deploy` block; the TF anchor still runs whenever the operator or CI
  deploys through the normal path.)
- **`helm upgrade --force-conflicts` clears an SSA field-manager conflict.** If a manual
  `kubectl edit/set/rollout` touched a controller/bot Deployment during a broken window, `kubectl`
  (op=Update) co-owns fields that helm (op=Apply) wants, and the deploy fails with a server-side-apply
  conflict on `.image` / `.checksum/config` / deployment annotations. Re-run with `--force-conflicts`.
  The deploy CLI passes unknown flags straight through to helm (`parse_known_args` → appended in
  `deploy_cli/helmops.py`), so `poetry run deploy prd/kubecoder --force-conflicts` works too. Clearing
  `managedFields` by hand does **not** help — the API server reconstructs it.

## The one-time cutover: standing up dev and gating prd

The dev→prd model is stood up by **committing + pushing** — the HelmCharts pipeline picks up the new
`dev` stage automatically (its per-stage `_shared` terraform creates the `zpool5/kubecoder-dev` dataset
at a **20G** quota, then `helm upgrade`), and DNS for `kubecoder-dev.home` registers from the
`service.controller.serverName` annotation (`charts/kubecoder/templates/controller-service.yaml`) — no
hand-run TF, no separate DNS step. The one hazard is that flipping the Jenkinsfile to `dev-*` **freezes
prd's `:latest`** (nothing builds it any more), so prd's tracking tag must be seeded from the current
live image *before* the prd repin takes effect, or prd would resolve `prd-latest` to nothing. Order:

1. **Land (commit) the config.** The HelmCharts `dev` stage + the stage-derived TF dataset/quota fix +
   the prd repin `:latest` → `:prd-latest`, and the Jenkinsfile `dev-*` flip + `Jenkinsfile.deploy-prd`.
   (All merged as slice 106 tasks 02 and 04.)
2. **Operator seeds the dev OpenBao leaves** (`eso/prd/kubecoder/dev/*`) — before dev first deploys —
   by running `scripts/seed-dev-openbao.sh` against an authenticated `bao` session, supplying the dev
   Telegram bot token and a new dev GitHub PAT.
3. **One-time `crane` retag** of the current `kubecoder-*:latest` → `:prd-latest`, seeding prd's new
   tracking tag from the current live digest so the prd repin is a no-op drift and prd never loses its
   image.
4. **Push HelmCharts + KubeCoder.** The pipeline stands up `kubecoder@dev` (dataset + deploy) and holds
   prd on `prd-latest` (= current bits). Downtime is tolerated (prd is not yet in-env "production"); a
   push is a shared-repo, all-charts deploy trigger — coordinate with parallel sessions.
5. **First push to `main`** builds `dev-*` → `kubecoder@dev` redeploys with the change; validate on dev.
6. **First `Deploy-PRD` promotion** moves `prd-latest` and prd rolls.

**Division of labour.** The agent does all repo changes, the one-time `prd-latest` bootstrap retag, and
drives the stand-up by committing + pushing (the pipeline stands up dev — no hand-run TF/deploy). The
operator does exactly two things when ready: create the Jenkins `KubeCoder/Deploy-PRD` job (SCM = the
KubeCoder repo, param `source_build`; the dev deploy reuses the existing main-push webhook), and run
the seeding script (step 2). The stale `:latest` tag is left orphaned (harmless). Manual/local
fallback — rarely needed, the pipeline does it on push — is `source scripts/bao-login.sh` (Ansible)
then `scripts/setup-env.sh prd` (HelmCharts), per those repos' CLAUDE.md.
