# Cross-repo tasks — HelmCharts, DockerImages, Ansible

The chart (`/work/HelmCharts`), the images (`/work/DockerImages`) and the node's provisioning
(`/work/Ansible`) are separate repos with their own deploy triggers. A slice that needs them plans
them as ordinary tasks, but the task runner's machinery reaches only `/work/KubeCoder` — so the
plan must supply everything the runner does not. The workflow itself is
[task-workflow.md](task-workflow.md); what a chart or image change costs once it *is* deployed is
[deploy-operations.md](../operations/deploy-operations.md).

## What the runner does, and does not, do

- **`project: root`.** `task.json`'s `project` must name one of the runner's project
  directories (`PROJECT_DIRS`), all inside `/work/KubeCoder`; there is no key for a sibling repo. `root` is the one
  that fits — it also puts the writer's cwd at the repo root, so the session loads **KubeCoder's**
  `CLAUDE.md`, not the sibling's. Name the sibling's `CLAUDE.md` in the task's required reading.
- **No branch, no merge, no dirty-check.** Every git call the runner makes runs with `cwd` at the
  KubeCoder root — the `task/<slice>-<id>` branch, the fast-forward merge, and the "an agent left
  uncommitted changes" bail all cover KubeCoder alone. A sibling repo is never branched, staged,
  reset or merged, and **a dirty sibling tree is invisible**: nothing but the plan will catch it.
- **The gate never runs there.** For `root` the gate is five checks — `ruff check`, the workspace
  pytest, `mkdocs build --strict` on the manual, and the worker's and the extension's own gate
  scripts. The reviewer's dispatch says as much: its green line carves out "work this task landed
  in a sibling repo … is outside it and yours to verify".
- **The review diff is empty.** The reviewer gets the KubeCoder branch's diff. For a task whose
  whole change is in a sibling repo that diff is empty — **state in the plan that this is
  expected**, or the review reads it as an unimplemented task. Specs-repo edits (`decisions.md`)
  are invisible the same way and take the same artifact below.

## Shaping the tasks

- **One repo per task** — never a sibling-repo edit mixed with KubeCoder code, by the same rule
  that stops a task spanning two projects.
- **Producer first.** The sibling change that creates what the KubeCoder side consumes goes in the
  earlier task, with the interface — exact paths, names, keys — pinned in its `plan.md` and
  restated verbatim in the consumer's. The typical shape runs image, then the chart overlays that
  declare the paths the image exposes, then the controller change that reads them, then docs.
- **Ordering buys reviewability, not live consistency.** Nothing in a sibling repo takes effect
  until the operator green-lights a push and a deploy, so the intermediate states between tasks
  never run anywhere. Where two halves must reach the cluster in one deploy, say so as a
  requirement in `slice.md` rather than encoding it in task order.

## Executing: commit in the sibling repo, record it in the task folder

- **Commit there, straight to its `main`**, as its own commit, **staging files by name** — the
  sibling repos are working trees shared with parallel sessions, so `git add -A` sweeps up other
  people's work.
- **Never push, never deploy.** Both need the operator's explicit green light; the task stops at
  prepared and committed.
- **Write a `<thing>_change.md` in the task folder** before the verdict — `chart_change.md`,
  `image_change.md`, `specs_change.md` and `script_change.md` are the names in use. It carries the
  repo, the commit sha, the files touched, the `git -C <repo> show <sha>` command, and the
  **verbatim output** of the verification below. Pre-existing dirt in the sibling tree is named
  there and left alone.
- **Give the reviewer its job**: read the artifact, inspect the commit, re-run the check. A missing
  artifact, a dirty sibling tree, or a failing assertion is a finding.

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
before/after render — first normalising the `deployment.timestamp` pod annotation, which moves on
**every** render and otherwise buries the real hunks.

## DockerImages: static verification; the build is deploy-owed

The sandbox has no docker daemon and no `registry:5000` access, so an image change is verified
**statically**: the exact `ENV`/`COPY` lines and their paths, what the image deliberately does
*not* bake (an overlay masks whatever sits at its path), and what a downstream image inherits via
`FROM`. The runtime confirmation is a deploy-gated live check. Record which checks ran and say
plainly that the build was infeasible; never skip it silently.

`/work/Ansible` carries no verification recipe of its own; everything above applies unchanged.
