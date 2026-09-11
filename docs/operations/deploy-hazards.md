# Deploy hazards — the failure modes that recur

Six ways a KubeCoder deploy goes wrong, and one way it silently does not stick. All of them follow
from two structural facts, so start there. The deploy paths themselves are
[deploy-operations.md](deploy-operations.md); how to sequence a coupled config-key change through
them is [config-key-rollout.md](config-key-rollout.md).

- **The controller reads its config once, at startup.** `load_config` runs in
  `controller/src/kubecoder_controller/main.py`; there is no file watcher and no hot reload, so a
  ConfigMap change only takes effect on a pod restart.
- **Each stage is reconciled to committed state.** Nothing a deploy applies survives being absent
  from git — the next target-state run overwrites it.

## A `controllerConfig` key and its chart value are coupled, both ways

The controller's config models derive from `ConfigModel`, which sets `extra="forbid"`
(`controller/src/kubecoder_controller/config.py`). That makes the coupling between a config *field*
and the chart *value* that supplies it two-sided and strict:

- **Unknown key** — old controller image + new ConfigMap → pydantic rejects the **extra** key → the
  controller refuses to start. `extra="forbid"` rejects it *before* any default is consulted, so
  this direction is the same outage for every key, defaulting or not.
- **Missing key** — new controller image + old ConfigMap → pydantic rejects the **required** field
  that is absent → the controller refuses to start. A field that **defaults** does not reach this at
  all: it boots on its default — unless a startup guard refuses it, which is its own hazard below.

Removing a key is the same pair mirrored, and its two orderings fail differently. **App first** (new
image without the field, ConfigMap still carrying the key) is the unknown-key direction — an outage
for every key. **Chart first** (ConfigMap without the key, old image still declaring the field) is
the missing-key direction, so the outcome turns on how the *old* model declared it. A **defaulting**
old field boots on its default and the loss shows up as degraded function rather than a dead
controller — drop `headlampLogsUrl` ahead of the image that stops declaring it and `GET /logs/{envId}`
starts 404ing while everything else serves. A **required, no-default** old field hits the missing-key
rejection above and refuses startup: an outage, not a degradation.

So *which* of the two you get is a property of the key, never of the direction alone — and it is the
same split that decides whether the change can be staged across two deploys at all. A key that
**defaults** can be, in a direction-dependent order; a **required, no-default** key cannot, and pays
a residual prd window instead ([config-key-rollout.md](config-key-rollout.md)).

The chart wires the coupling tight on purpose: `controllerConfig` renders verbatim into the
`kubecoder-controller-config` ConfigMap (`templates/controller-config.yaml`, mounted into the
controller container —
[the pod's volume set](../platform/controller-pod-containers.md#the-pods-volume-set)), and the
Deployment's
`checksum/config: {{ .Values.controllerConfig | toYaml | sha256sum }}` annotation ties a change in it
to a pod roll. The roll does not depend on that annotation, though: the same pod template carries a
`deployment` annotation re-rendered from `now()` on every helm render, so **any** chart push rolls
the controller pod, and the fresh pod re-parses the whole config against whatever image it happens to
be running ([deploy-operations.md](deploy-operations.md)).

## A required contract field between two Deployments has a rollout skew window

The controller, the bot and the MCP adapter are separate Deployments that roll on independent
timelines, so for the length of a handover the two halves of a contract are not the same build
([change-discipline.md](../conventions/change-discipline.md)). **Adding a required field to a shared
wire model — or removing one — is therefore a sequencing hazard in both directions**: the models are
`extra="forbid"`, so the payload one side sends is a shape the other rejects. It is an observed
failure shape, not a theoretical one — a required-field add has produced a bot that could not
validate the controller payload it was handed, for as long as the two halves were out of step.

The contract is **not** relaxed to close it: no optional-with-default on a wire field, D170 stands.
Three things make the window survivable instead.

- **Neither side outlives its own handover.** The controller and the bot both roll under `Recreate`,
  and both pod templates re-stamp the `deployment` annotation on every render, so a deploy
  terminates each old pod before its replacement starts
  ([deploy-operations.md](deploy-operations.md)). The window is therefore how long the two
  replacements take to both be up — not how long an old pod is willing to keep serving the old
  shape. A boot that fails does not hold it open either: it takes that half down entirely, which is
  the next section rather than this one. The controller container's `startupProbe` budget bounds
  how long a merely slow boot keeps the pod out of the Service
  ([controller-pod-containers.md](../platform/controller-pod-containers.md)).
- **A frame the client cannot read is skipped, not fatal.** The bot's fleet subscription drops a
  frame whose payload fails validation, logs it, and keeps the stream
  ([fleet-subscription.md](../../bot/docs/runtime/fleet-subscription.md)) — so a skewed `Environment`
  costs the cards it could not render, never the connection.
- **Every failure on that subscription is a reconnect.** A new bot dialling a controller that does
  not yet serve the route takes a `4xx` and re-dials at the bounded backoff; an old bot with no
  subscriber simply hears nothing. Both halves close themselves the moment the second Deployment
  lands, and the reconnect's own `GET /environments` is what reconciles whatever moved meanwhile — the
  seed then edits the cards and lists on screen onto it
  ([event-rendering.md](../../bot/docs/runtime/event-rendering.md)). In
  between, per D024, the operator's `Envs` or `/ls` still fetches current truth. So a frame lost in
  the window costs its **announcement**, which nothing replays, and not the card, which the next
  connect brings back up to date.

## The two repos deploy independently — a half-deploy takes the stage down

App code lives in `/work/KubeCoder`, the chart in `/work/HelmCharts`, and they have separate deploy
triggers. When a change spans both, whichever lands first carries only one half of a coupled pair
and the new controller pod crashloops until the second half arrives.

The pair is not only a config key and its field: **any chart edit that references something only a
newer image provides** is one — a probe path the image starts serving, a flag or environment variable
it starts reading. Its failure is that edit's own: an `httpGet` probe aimed at a path the running
image 404s drops the pod out of its Service on readiness and restarts it into `CrashLoopBackOff` on
liveness.

**That is an outage, and CI still reports success.** The controller runs `replicas: 1` under
`Recreate` ([deploy-operations.md](deploy-operations.md)), so the old pod is gone before the
replacement is tried — a crashlooping new pod leaves the stage with no controller at all, and the
bot and the adapter with nothing to call. The pipeline does not notice: its `deploy wait` step is
`kubectl rollout status` per workload with failures deliberately swallowed
(`helmops.wait_for_rollouts` runs each with `check=False`), and `helm upgrade --install` is issued
without `--wait`. **A half-deploy leaves a green Jenkins build over a crashlooping ReplicaSet and
nothing serving.**

**Playbook, and it is direction-dependent.** *Adding* a key, or a chart edit that needs new image
content: push **KubeCoder first** — it builds the
new image and moves `dev-latest` — then push **HelmCharts**, whose deploy resolves the *new* digest
against the *new* chart value and heals atomically. *Removing* a key that **defaults** inverts that:
the chart push goes first, because the intermediate state that boots is the one where the key is
absent and the still-current image's model covers it. Removing a **required, no-default** field has
no clean order in either direction ([config-key-rollout.md](config-key-rollout.md)).
`IaC/HelmCharts` sets `disableConcurrentBuilds` and can queue behind the shared IaC lock, so the
healing deploy may sit for minutes; that is queueing, not a hang.

**Verify the heal explicitly**: the new controller ReplicaSet pod is `1/1 Running`, and the live
`kubecoder-controller-config` ConfigMap in the stage's namespace carries the change. Where the key
changes what an env **pod** carries — a mount, a port, an `env.json` field — a healthy controller is
only half of it: the running env pods keep the shape they were composed with until each is next
recreated. On prd the two
halves move through two separately-triggered pipelines and cannot land in one action at all: prd's
image moves only through `Deploy-PRD`, and a chart push reconciles prd whichever stage it was aimed
at ([deploy-operations.md](deploy-operations.md)). For image content that settles the order —
**`Deploy-PRD` first, the chart push last**, because the push that flips dev flips prd with it. For
a config key the order turns on whether the key defaults, which is the whole subject of
[config-key-rollout.md](config-key-rollout.md).

## A defaulting key can still refuse startup, when a guard pairs it with something outside the file

The missing-key rule above is about pydantic. A **startup guard** is a second gate, and it can refuse
a config every model accepted ([config-model.md](../../controller/docs/config/config-model.md)). One
of them reads *outside* the config file: `sshd.stepCa` requires two things the deployment supplies
rather than the values tree — `KUBECODER_STEP_CA_PROVISIONER_PASSWORD`, which is an ESO leaf, and
`KUBECODER_STEP_CA_ROOT`, which must name a CA root certificate the controller can read on its own
filesystem, so the mount carrying that file is the other half of the pair
([controller-pod-containers.md](../platform/controller-pod-containers.md#the-pods-volume-set)).

That makes a **third** axis a coupled change can be half-landed on. `sshd` itself defaults, so the
key is safe to add in either order — but landing the ConfigMap half of `stepCa` before the ESO leaf
has materialised crashloops the controller under `Recreate` exactly as a half-deploy does, with the
same green build over it. The ESO half is also the slowest to observe: a leaf reaches the namespace
Secret on ESO's refresh, not on a push; the root's mount, by contrast, rides the same chart push as
the block that requires it.

So when a `controllerConfig` change names a secret, the playbook above gains a step before the chart
push: **confirm the Secret carries the key in that stage's namespace.** A guard that reads nothing
but the config file needs no such step; one that stats a path — `stepCa`'s root — adds a second
thing to confirm, that the pod template mounts a readable file at exactly the path it hands the
controller.

## Concurrent slice sessions share dev

Several `/dev:run-slice` sessions run in parallel against the same `main` and the same `kubecoder@dev`.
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
helm (`parse_known_args` → appended in `deploy_cli/helmops.py`), so the hand-deploy block
([deploy-operations.md](deploy-operations.md)) works with
`poetry run deploy prd/kubecoder --stage=<stage> --force-conflicts`. The flag belongs on the
command itself, **before** that line's trailing `#` comment — appended to the end of the line it
lands inside the comment and is silently dropped. Clearing `managedFields`
by hand does **not** help — the API server reconstructs it.
