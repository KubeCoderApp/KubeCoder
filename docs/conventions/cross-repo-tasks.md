# Cross-repo phases — HelmCharts, DockerImages, Ansible

The chart (`/work/HelmCharts`), the images (`/work/DockerImages`) and the node's provisioning
(`/work/Ansible`) are separate repos with their own deploy triggers. A slice that needs them plans
them as ordinary phases whose `Target:` names the sibling repo (`../HelmCharts`); the run loop
roots its branch, merge and dirty-checks there (the dev plugin's `run-loop.md`). What a chart or
image change costs once it *is* deployed is
[deploy-operations.md](../operations/deploy-operations.md).

## What the loop does, and does not, do there

- **Branch, merge, dirty-check: yes.** The driver branches `phase/<slice>-P<id>` in the sibling
  repo, ff-merges it into that repo's base branch, and bails on an uncommitted sibling tree at an
  agent boundary — the sibling is a first-class target.
- **The gate follows the sibling's own conventions.** A sibling with a `.kubecoder/project.yaml`
  gates through `kc project test` from its own root. **HelmCharts carries one**: a `root` project
  whose `test` is `cexec iac poetry run pytest` — hermetic unit tests over `tools/`, no cluster and
  no `helm` subprocess — so the driver runs a real gate on a chart phase and the reviewer is told a
  real test state. That suite's dependency group is optional, so a rebuilt environment needs the
  manifest's own `setup:` (`cexec iac poetry install --with test --no-interaction`) run by hand once
  before it is green; without it the phase reports red for a reason unrelated to its diff.
  **DockerImages and Ansible carry no manifest**, so there is no deterministic gate for them: the
  reviewer is told the test state is unverified, and the *phase's verification recipe below is the
  gate* — the executor runs it, the reviewer re-runs it.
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

The manifest's gate covers `tools/`, not the chart: there is no `helm unittest` harness here, and
**no KubeCoder test reads the real `values.yaml`** — the repos are checked out independently and the
suite has deliberately never carried that dependency. Do not add one. A chart edit's own
verification is the recipe below, which the phase runs on top of `kc project test`:

```bash
cd /work/HelmCharts
cexec iac helm template --namespace kubecoder-prd kubecoder-prd charts/kubecoder \
  -f configs/prd/kubecoder/prd/values.yaml --set global.environment=prd > /tmp/render-prd.yaml
```

`helm` lives in the `iac` toolchain sidecar, not the dev container
([live-verification.md](../operations/live-verification.md)); the redirect runs in the dev
container's shell, and `/tmp` is one shared emptyDir across the dev container and every tool
sidecar (D117), so the next step reads the same file whichever container it runs in.

That is the invocation the deploy CLI builds for this release (`poetry run template prd/kubecoder
--stage=prd` is the wrapper). Calling `helm` directly — under the sidecar prefix or not — is the
one sanctioned exception to HelmCharts' own rule that every operation goes through
`poetry run deploy`: a render is not a deploy. Repeat with the
`configs/prd/kubecoder/dev/values.yaml` overlay, namespace `kubecoder-dev` and
`global.environment=dev` when the change can reach either stage.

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

## DockerImages: build it, then read what a build cannot show

This section governs the *procedure* for an image change the operator has asked for. It does not make
toolchain-image contents KubeCoder's to maintain — those are the operator's, per
[the manual's `toolchains` reference](../../manual/docs/reference/controller-yaml.md#toolchains).

An environment that sets `imageBuilder: true` in its `.kubecoder/config.yaml`, on a deployment that
carries an image builder, has the `kaniko` client and a builder sidecar
([image-builder.md](../platform/image-builder.md)), so an image change is verified by **building**
it:

```bash
cd /work/DockerImages
kaniko --context <image-dir> --no-push --timeout 0
```

Nothing is pushed and no tag moves. That proves the Dockerfile is well-formed and that every step
still resolves; comparing its step and package set against a baseline build of the unmodified image
is what shows the intended thing changed.

Two things a build cannot show, and they stay a static read: what the image deliberately does *not*
bake (an overlay masks whatever sits at its path), and what an edit to a **base** image gives its
children — `FROM registry:5000/<base>:latest` resolves to the *published* base, so a child built
here does not yet carry what the base's edit added. Read that off the base's own package list rather
than chasing it in the child, and never restore a removed line to make a build green. The runtime
confirmation lands in the test phase's live checks.

Record which checks ran, and say plainly when a build was genuinely infeasible — never skip it
silently.

`/work/Ansible` carries no verification recipe of its own; everything above applies unchanged.
