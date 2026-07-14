# prd deploy operations & hazards

How KubeCoder deploys, and the failure modes that recur. **Pushing to a remote and deploying to
prd ALWAYS require the operator's explicit green light** (root `CLAUDE.md` carries that hard
rule); everything below happens only after it.

## The two deploy paths (the happy path)

**App changes (controller / bot / worker) — push to deploy.** Commit and push `origin/main`; CI
(`Jenkinsfile`) runs validate (`uv sync` + ruff + pytest) → the contracts drift gate → builds the
three app images → triggers the HelmCharts **target-state** pipeline, which rolls `kubecoder-prd`
to the new digest — and with it **every running env** (see "A deploy restarts every running env"
below). Rollback = redeploy the prior digest. Push mechanics: `gh` is not installed, so supply
`$GIT_TOKEN` via a one-shot inline helper —
`git -c credential.helper= -c credential.helper='!f(){ echo username=x-access-token; echo "password=$GIT_TOKEN"; }; f' push origin main`.
Track the build with `tools/ai_workflow/track_build.py` (never hand-poll Jenkins).

**Chart changes (`/work/HelmCharts`).** **Not a harmless config push: it rolls the controller pod and,
with it, every running env** — every in-flight Claude session dies (see "A deploy restarts every
running env" below). A one-line value tweak costs exactly as much as an app deploy. Edit the chart
under `charts/kubecoder/` (per-stage values under `configs/prd/kubecoder/`); then, in **one** shell
(the env doesn't persist across Bash calls):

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
namespace. KubeCoder is not in active use yet, so below-a-push cluster actions (recreate envs,
inspect pods/logs/events) are free to take while debugging. The SSH key at
`/work/Obsidian/Attachments/id_ed25519_ansible` reads prd cluster state read-only. Still
operator-driven: OpenBao/ESO secret changes and standalone terraform / ansible-playbook runs —
prepare, propose the exact command, wait.

## A deploy restarts every running env

**Every deploy restarts every *running* environment — app deploy or chart-only deploy alike.** That
is a hard rule, not a side effect. The controller↔worker surface carries no backwards compatibility by
policy ([change discipline](../conventions/change-discipline.md)), so an env left on the old worker
while the controller moves on is **broken**, not merely stale — rolling it is the only correct outcome.

**The trigger is any helm render, not a new image.** The controller's deploy stamp is re-rendered on
*every* render (below), so it moves whether or not an app image changed. Both deploy paths above roll
it: pushing app code, **and** a chart-only / values-only `poetry run deploy prd/kubecoder`. There is no
such thing as a config-only push that leaves the envs alone.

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
- **The prd rollout is target-state, not imperative.** Pushing to `origin/main` builds images
  and fires `cicd.helmDeploy()` (Jenkinsfile, stage *Deploy Helm charts*), which drives the
  HelmCharts pipeline to reconcile prd to the **committed** chart with **digest-pinned** images.
  The live cluster is a projection of git, not of whatever was last applied by hand.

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
running. Get the pairing wrong and that fresh pod crashloops on parse.

## The two repos deploy independently — half-deploys crashloop, then self-heal

App code lives here; the chart lives in `/work/HelmCharts`. They have **separate deploy triggers**:
pushing KubeCoder builds a new image and rolls it; pushing HelmCharts deploys the chart (with the
current `:latest` digest). When a change spans both repos, whichever lands first carries only one
half of a coupled pair, and the controller crashloops until the second half arrives.

This is **not an outage**. The controller runs `replicas: 1` under a default RollingUpdate: the old
pod keeps serving until a new pod goes Ready, and the crashlooping new pod never does. The cost is
cosmetic — the first (half) deploy's `deploy wait` times out and paints that Jenkins build red.

**Playbook:** push **KubeCoder first** (it builds the new image and moves `:latest`), then push
**HelmCharts** — its deploy resolves the *new* `:latest` digest against the *new* chart value and
heals atomically. The HelmCharts job serializes (`disableConcurrentBuilds`) and can queue behind
the shared IaC lock, so the heal deploy may sit for minutes; that is queueing, not a hang.
**Verify the heal:** the new controller ReplicaSet pod is `1/1 Running`, and the live
`kubecoder-controller-config` ConfigMap contains the new field.

## Concurrent slice sessions share prd — a lagging deploy reverts a live one

Several `/run-slice` sessions run in parallel against the same `main` and the same prd cluster.
Because the rollout is target-state and digest-pinned, **a deploy from a slice whose code is behind
`main` can silently revert another slice's live change**: it rolls an image built from `main` (which
lacks the other slice's config support) against a ConfigMap that already carries the other slice's
fields — and the pod crashloops on config it cannot parse.

The crash is **masked, then delayed**, because config is read only at startup. A pod that started
*before* the ConfigMap gained the new fields keeps serving on stale in-memory config — `0` restarts,
`/healthz` 200 — so the deploy looks clean. It crashloops only when that pod *restarts* into the new
config. Do not trust "0 restarts, serving 200s" immediately after a deploy if a concurrent slice may
have touched the ConfigMap.

**Before pushing/deploying, check for a concurrent slice's deploy that is ahead of `main`:** compare
the live `kubecoder-controller-config` ConfigMap against what `main`'s `ControllerConfig` accepts. A
field or value that `main` cannot parse is the tell.

**Fix:** do **not** ship a `main` build that lacks the other slice's already-deployed config support,
and do not revert the other slice's config to make the older code valid (that throws away its live
verification). Instead **rebase the lagging slice onto `main` and ship one combined build** that is a
superset of both. Diverging contracts make this mandatory: if each slice changed a different contract
enum, neither image is a clean superset and they cannot co-exist on prd until both are on `main`.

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

Because prd is reconciled to committed HelmCharts, **an unpushed local `poetry run deploy` from
`/work/HelmCharts` is temporary.** The next target-state run — e.g. triggered by any
`registry:5000/kubecoder-*` image build — reconciles the cluster back to the committed chart and
re-pins images to their git-resolved digests, overwriting a hand-applied `:latest` and any local-only
chart edit. To make a chart change durable it must be **committed and pushed** so the committed state
carries it. (Pushing HelmCharts is itself a deploy trigger, so it is gated exactly like any push.)

## Sandbox deploy mechanics: helm directly, and the SSA field-manager fix

CLAUDE.md's canonical operator command is `poetry run deploy prd/kubecoder`, which runs
`TF infra apply → helm upgrade --install → TF config` (`tools/deploy/deploy_cli/main.py`) and thereby
also applies the chart's terraform-backed storage anchor. Two operational notes for running it from
the sandbox:

- **The sandbox cannot run the terraform stage.** `scripts/setup-env.sh prd` does not export the
  homelab TF provider credentials in the sandbox, so the TF step fails before helm is reached. The
  storage anchor is idempotent and already applied, so the workaround is to invoke **`helm upgrade`
  directly** with the resolved image digests and the prd values file, skipping TF. (This is a
  sandbox-only substitution for the `poetry run deploy` block; the TF anchor still runs whenever the
  operator or CI deploys through the normal path.)
- **`helm upgrade --force-conflicts` clears an SSA field-manager conflict.** If a manual
  `kubectl edit/set/rollout` touched a controller/bot Deployment during a broken window, `kubectl`
  (op=Update) co-owns fields that helm (op=Apply) wants, and the deploy fails with a server-side-apply
  conflict on `.image` / `.checksum/config` / deployment annotations. Re-run with `--force-conflicts`.
  The deploy CLI passes unknown flags straight through to helm (`parse_known_args` → appended in
  `deploy_cli/helmops.py`), so `poetry run deploy prd/kubecoder --force-conflicts` works too. Clearing
  `managedFields` by hand does **not** help — the API server reconstructs it.
