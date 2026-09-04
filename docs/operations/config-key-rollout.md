# Landing a `controllerConfig` key change across the two repos

A `controllerConfig` key and the controller field that consumes it live in different repos with
different deploy triggers, and dev and prd advance through different pipelines — so a coupled change
is a **sequence**, not a deploy. This page is that sequence, per direction, and exactly which window
each ordering closes. Why the coupling is strict and how it fails is
[deploy-hazards.md](deploy-hazards.md); whether a new key has to default at all is
[config-model.md](../../controller/docs/config/config-model.md) (D191).

## The facts every ordering turns on

- **A chart push is not stage-scoped.** `IaC/HelmCharts` reconciles a release when its chart sources
  or *its whole config tree* changed — any stage's overlay, plus `_shared` — so a push touching only
  `configs/prd/kubecoder/dev/values.yaml` reconciles the **prd** release too
  ([deploy-operations.md](deploy-operations.md)).
- **That reconcile is never inert.** Every render re-stamps the controller pod template's
  `deployment` annotation from `now()`, so each reconciled stage gets a new pod template, a new
  ReplicaSet, and a controller that restarts and **re-parses its config** — on any chart push, not
  only one that touches `controllerConfig`.
- **prd's two halves have two triggers.** prd's ConfigMap moves only through a chart push; prd's
  image moves only through the operator-gated `KubeCoder/Deploy-PRD` promotion. A key and the field
  that consumes it therefore **cannot** land on prd in one action.
- **A half-landed pair takes the stage's controller down, and the build still goes green.**
  `helm upgrade` runs without `--wait` and `wait_for_rollouts` swallows failures with `check=False`,
  and the Deployment rolls under `Recreate`, so the old pod is already gone when the new one fails
  to boot ([deploy-hazards.md](deploy-hazards.md)). Every step below is verified by looking, never
  by the build going green.
- **Which file the value goes in is part of the ordering.** `controllerConfig` is declared per stage
  — the shared chart default `charts/kubecoder/values.yaml` and the two overlays under
  `configs/prd/kubecoder/{dev,prd}/` ([stages.md](stages.md)) — and it renders verbatim from the
  merged values, so a key declared in the **shared default** is in both stages' ConfigMaps from that
  one push. `max_tunnels:` is the live instance — no overlay sets it, so it reaches dev *and* prd
  from that one declaration — and `headlampLogsUrl:` is declared there too, rendering as an explicit
  null wherever an overlay does not set it. "Put it in the chart" is not precise enough to act on.

## A key that defaults: the ordering that keeps prd out of crashloop (D191)

**Adding a key.**

1. **KubeCoder push** — the new field on the model, optional-with-default. dev rolls onto an image
   that knows the key.
2. **HelmCharts push** — the value in `configs/prd/kubecoder/dev/values.yaml` **only**. Not the
   shared chart default: that renders into prd's ConfigMap in the same push, against prd's older
   image, which is the unknown-key direction. This push does reconcile prd (fact 1), and what makes
   it safe is not that prd is untouched but that prd's fresh pod re-parses against a ConfigMap *and*
   an image that both still lack the key — so it boots. prd's controller cycles on this step; check
   it rather than skipping it.
3. **`Deploy-PRD`** — prd gets the image that knows the key, and boots on the key's model default.
4. **HelmCharts push** — the value into `configs/prd/kubecoder/prd/values.yaml`.

**Removing a key** is the reverse, and its chart half is one push.

1. **HelmCharts push** — drop the key from both overlays, and from the shared default if it is
   declared there. Both stages then run their still-current image against a ConfigMap missing a field
   their model defaults, so both boot.
2. **KubeCoder push** — retire the field; dev rolls onto an image that no longer declares it.
3. **`Deploy-PRD`** — promote that image to prd.

Both orderings are legal **only because the key defaults**. The reverse of either lands an unknown
key on a model that does not define it, and `extra="forbid"` rejects that before any default is
consulted.

### What the ordering closes, and what it does not

It closes the **refuse-to-start** window: no crashlooping new ReplicaSet, no pod that never goes
Ready, no stage left without a controller while it waits for the other repo.

It does **not** make the pair atomic. On add, prd runs the new image on the key's *model default*
between steps 3 and 4; on remove, prd runs without whatever the key fed between steps 1 and 3. Both
are behaviour intervals, and prd really does run on the default during one of them — so the default
has to be a **safe resting value**, not a placeholder written to satisfy the model.

And it vouches for the key's **presence**, never its value. The models validate what they accept —
`exposure.dnsSuffix` against RFC 1123, each annotation map's keys and value templates, each
`kubeconfigs` entry ([config-model.md](../../controller/docs/config/config-model.md#startup-guards))
— so a key that defaults still refuses startup on a value they reject, in every stage whose ConfigMap
the push renders it into. Ordering closes nothing there; the render-load check before the push does
([cross-repo-tasks.md](../conventions/cross-repo-tasks.md)).

### When the default is already the value

A key whose model default *is* what a stage should run needs only step 1. From the moment an image
knows the key, that stage boots on the default and behaves exactly as it did before the key existed
— so steps 2 and 4 add an explicit declaration rather than a behaviour change, and leaving them
outstanding leaves nothing half-landed. This is the shape a key extracted from a hard-coded literal
takes: the extracted value becomes the default, and the chart only has to catch up before that
default is dropped or changed, at which point the ordering above applies in full.

## A required, no-default key: the residual prd window

For a key that cannot default, no ordering closes anything on prd — the two pipelines are separately
triggered, so one of the two intermediate states is always a controller that refuses to start.
Splitting the work *relocates* the window to promotion time; it does not remove it.

**Least bad is the chart push first, then `Deploy-PRD`.** Both orderings crashloop the new
ReplicaSet with no old pod left behind it, but promotion additionally moves all seven `prd-latest`
tags — including the worker, which env pods bind at pull time from that mutable tag
([deploy-operations.md](deploy-operations.md)). Promoting into a prd whose controller cannot boot
therefore means any env pod recreated in the window pulls the **new** worker against the **old**
controller, with no upgrade roll to correct it: that pass runs only when a new controller boots
([upgrade-roll.md](../../controller/docs/lifecycle/upgrade-roll.md)). Chart-first keeps the broken
half confined to the ConfigMap.

Run the two back to back, expect a transient crashlooping new ReplicaSet and a prd with no controller
as the normal shape of the window, and **verify the heal explicitly** afterwards — the new
controller ReplicaSet pod `1/1 Running` and the live ConfigMap carrying the change
([deploy-hazards.md](deploy-hazards.md)). `externalBaseUrl` and `internalBaseUrl` are this case as it
stands: required, no default, and chart-delivered.
