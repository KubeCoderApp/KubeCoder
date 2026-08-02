# Cross-repo phases — HelmCharts, DockerImages, Ansible

The chart (`/work/HelmCharts`), the images (`/work/DockerImages`) and the node's provisioning
(`/work/Ansible`) are separate repos with their own deploy triggers. A slice that needs them plans
them as ordinary phases whose `Target:` names the sibling repo (`../HelmCharts`); the run loop
roots its branch, merge and dirty-checks there ([run-loop.md](run-loop.md)). What a chart or
image change costs once it *is* deployed is
[deploy-operations.md](../operations/deploy-operations.md).

## What the loop does, and does not, do there

- **Branch, merge, dirty-check: yes.** The driver branches `phase/<slice>-P<id>` in the sibling
  repo, ff-merges it into that repo's base branch, and bails on an uncommitted sibling tree at an
  agent boundary — the sibling is a first-class target.
- **The gate follows the sibling's own conventions.** A sibling with a `.kubecoder/project.yaml`
  gates through `kc project test` from its own root. **HelmCharts, DockerImages and Ansible carry
  no manifest**, so there is no deterministic gate: the reviewer is told the test state is
  unverified, and the *phase's verification recipe below is the gate* — the executor runs it, the
  reviewer re-runs it.
- **The session still spawns in KubeCoder.** Agent definitions resolve from the invoking repo, so
  the executor's session cwd is the KubeCoder root and the dispatch names the sibling path. The
  sibling's `CLAUDE.md` is not auto-loaded — the phase's plan section points at it when its rules
  matter.

## Shaping the phases

- **One repo per phase** — never a sibling-repo edit mixed with KubeCoder code.
- **Producer first.** The sibling change that creates what the KubeCoder side consumes goes in
  the earlier phase, with the interface — exact paths, names, keys — stated in the plan where
  both phases' executors read it. The typical shape runs image, then the chart overlays that
  declare the paths the image exposes, then the controller change that reads them.
- **Ordering buys reviewability, not live consistency.** Nothing in a sibling repo takes effect
  until a push and a deploy, so the intermediate states between phases never run anywhere. Where
  two halves must reach the cluster in one deploy, say so in the plan's requirements rather than
  encoding it in phase order.
- Commits in a sibling repo go **straight to its `main`** on merge, **staged by name** — the
  sibling repos are working trees shared with parallel sessions.

## HelmCharts: render → extract → load

There is no `helm unittest` harness for this chart, and **no KubeCoder test reads the real
`values.yaml`** — the repos are checked out independently and the suite has deliberately never
carried that dependency. Do not add one. The verification is:

```bash
cd /work/HelmCharts
helm template --namespace kubecoder-prd kubecoder-prd charts/kubecoder \
  -f configs/prd/kubecoder/prd/values.yaml --set global.environment=prd > /tmp/render-prd.yaml
```

That is the invocation the deploy CLI builds for this release (`poetry run template prd/kubecoder
--stage=prd` is the wrapper). Calling `helm` directly is the one sanctioned exception to
HelmCharts' own rule that every operation goes through `poetry run deploy` — a render is not a
deploy. Repeat with the `configs/prd/kubecoder/dev/values.yaml` overlay, namespace `kubecoder-dev`
and `global.environment=dev` when the change can reach either stage.

Then parse the `kubecoder-controller-config` ConfigMap's `data['controller.yaml']` out of the
stream (filter `isinstance(d, dict)` first — it yields non-dict documents) and load it through the
controller's own parser, **from `/work/KubeCoder`**:

```bash
cd /work/KubeCoder
uv run --package kubecoder-controller python -c \
  'from kubecoder_controller.config import load_config; print(load_config("/tmp/controller.yaml"))'
```

That load is the real gate: the config models forbid extra keys and `load_config` runs the startup
guards, so a malformed catalog fails here exactly as it would fail the rollout (the guards:
[controller/docs/config/config-model.md](../../controller/docs/config/config-model.md#startup-guards)).
Assert on the loaded objects, never on the YAML text. For a change that should be narrow, diff a
before/after render — first normalising the `deployment:` pod annotation, which moves on **every**
render and otherwise buries the real hunks under one per pod template. The key is `deployment:`;
`deployment.timestamp` is the name of the `charts/shared/_helpers.tpl` template that emits it and
appears nowhere in the render.

## DockerImages: static verification; the build is deploy-owed

The sandbox has no docker daemon and no `registry:5000` access, so an image change is verified
**statically**: the exact `ENV`/`COPY` lines and their paths, what the image deliberately does
*not* bake (an overlay masks whatever sits at its path), and what a downstream image inherits via
`FROM`. The runtime confirmation lands in the test phase's live checks. Record which checks ran
and say plainly that the build was infeasible; never skip it silently.

`/work/Ansible` carries no verification recipe of its own; everything above applies unchanged.
