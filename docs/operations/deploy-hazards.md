# Deploy hazards — the failure modes that recur

Four ways a KubeCoder deploy goes wrong, and one way it silently does not stick. All of them follow
from two structural facts, so start there. The deploy paths themselves are
[deploy-operations.md](deploy-operations.md).

- **The controller reads its config once, at startup.** `load_config` runs in
  `controller/src/kubecoder_controller/main.py`; there is no file watcher and no hot reload, so a
  ConfigMap change only takes effect on a pod restart.
- **Each stage is reconciled to committed state.** Nothing a deploy applies survives being absent
  from git — the next target-state run overwrites it.

## A required config field and its chart value are one atomic unit

The controller's config models derive from `ConfigModel`, which sets `extra="forbid"`
(`controller/src/kubecoder_controller/config.py`). That makes the coupling between a config *field*
and the chart *value* that supplies it two-sided and strict:

- New controller image + old ConfigMap (a newly-required field missing) → pydantic rejects the
  **missing** field → the controller refuses to start.
- Old controller image + new ConfigMap (an unknown key present) → pydantic rejects the **extra**
  field → the controller refuses to start.

Removing a field is the same hazard reversed. **So a field and its chart value must land in one
`helm upgrade`** — they cannot be staged across two deploys.

The chart wires that coupling tight on purpose. `controllerConfig` renders verbatim into the
`kubecoder-controller-config` ConfigMap (`templates/controller-config.yaml`, mounted at
`/etc/kubecoder/controller.yaml`) and the controller Deployment carries
`checksum/config: {{ .Values.controllerConfig | toYaml | sha256sum }}`. Any `controllerConfig`
change therefore rolls the Deployment, and the fresh pod re-parses the config against whatever image
it happens to be running. Because `controllerConfig` is declared per stage, a field/value pair must
land in **both** overlays, or in the chart default they share, so neither stage is left
half-coupled ([stages.md](stages.md)).

## The two repos deploy independently — a half-deploy crashloops, quietly

App code lives in `/work/KubeCoder`, the chart in `/work/HelmCharts`, and they have separate deploy
triggers. When a change spans both, whichever lands first carries only one half of a coupled pair
and the new controller pod crashloops until the second half arrives.

**This is not an outage, and that is the problem.** The controller runs `replicas: 1` under the
default RollingUpdate, so the old pod keeps serving until a new pod goes Ready — and a crashlooping
pod never does. Nor does CI notice: the pipeline's `deploy wait` step is
`kubectl rollout status` per workload with failures deliberately swallowed
(`helmops.wait_for_rollouts` runs each with `check=False`), and `helm upgrade --install` is issued
without `--wait`. **A half-deploy leaves a green Jenkins build and a crashlooping ReplicaSet behind a
still-serving old pod.** Nothing tells you; you have to look.

**Playbook:** push **KubeCoder first** — it builds the new image and moves `dev-latest` — then push
**HelmCharts**, whose deploy resolves the *new* digest against the *new* chart value and heals
atomically. `IaC/HelmCharts` sets `disableConcurrentBuilds` and can queue behind the shared IaC
lock, so the healing deploy may sit for minutes; that is queueing, not a hang.

**Verify the heal explicitly**: the new controller ReplicaSet pod is `1/1 Running`, and the live
`kubecoder-controller-config` ConfigMap in the stage's namespace carries the new field. The same
pairing reaches prd only when a later `Deploy-PRD` promotes a build that carries both halves.

## Concurrent slice sessions share dev

Several `/run-slice` sessions run in parallel against the same `main` and the same `kubecoder@dev`.
Because the rollout is target-state and digest-pinned, **a push from a session whose code is behind
`main` can revert another session's live dev change**: it rolls an image built from `main` — which
lacks the other change's config support — against a ConfigMap that already carries the other
change's fields, and the new pod crashloops on config it cannot parse. Push does not touch prd, so
this is confined to dev.

The serializer is the devlock lease (D179): one session occupies `kubecoder@dev` for a whole
push → deploy → validate cycle. Its mechanics and the discipline around it are
[slice-test-plan.md](slice-test-plan.md). Even under the lease, **fetch and rebase onto
`origin/main` before pushing**, so the image you ship is a superset of what is already live.

**If a revert happens**, do not ship a `main` build that lacks the other change's already-deployed
config support, and do not revert that config to make the older code valid — that throws away its
live verification. Rebase the lagging work onto `main` and ship one combined build that is a
superset of both. Diverging contracts make this mandatory: if two changes each added a different
contract enum value, neither image is a clean superset and they cannot co-exist on dev until both
are on `main`.

## A hand-run deploy is transient

An unpushed local `poetry run deploy` from `/work/HelmCharts` lasts only until the next target-state
run for that release — triggered by any `registry:5000/kubecoder-*` image build, or by a change to
the chart, the config tree, `terraform-modules/` or `_providers/`. That run reconciles the cluster
back to the committed chart and re-pins images to their git-resolved digests, overwriting a
hand-applied tag and any local-only chart edit. To make a chart change durable, commit and push it —
which is itself a deploy trigger, and gated exactly like any other push.

## `helm upgrade --force-conflicts` clears an SSA field-manager conflict

If a manual `kubectl edit` / `set` / `rollout` touched a controller or bot Deployment during a
broken window, `kubectl` (`op=Update`) co-owns fields that helm (`op=Apply`) wants, and the next
deploy fails with a server-side-apply conflict on `.image`, `.checksum/config` or the deployment
annotation. Re-run with `--force-conflicts`. The deploy CLI passes unknown flags straight through to
helm (`parse_known_args` → appended in `deploy_cli/helmops.py`), so
`poetry run deploy prd/kubecoder --stage=<stage> --force-conflicts` works. Clearing `managedFields`
by hand does **not** help — the API server reconstructs it.
