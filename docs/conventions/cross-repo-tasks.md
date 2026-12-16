# Cross-repo phases — KubeCoderDeploy, DockerImages, Ansible, AnsibleSpecs

The chart and the stage config (`/work/KubeCoderDeploy`), the images (`/work/DockerImages`) and the
node's provisioning (`/work/Ansible`, with its spec repo `/work/AnsibleSpecs`) are separate repos
with their own deploy triggers. A slice that needs them plans them as ordinary phases whose
`Target:` names the sibling repo (`../KubeCoderDeploy`); the run loop roots its branch, merge and
dirty-checks there (the dev plugin's `run-loop.md`). What a chart or image change costs once it *is* deployed is
[deploy-operations.md](../operations/deploy-operations.md).

## What the loop does, and does not, do there

- **Branch, merge, dirty-check: yes.** The driver branches `phase/<slice>-P<id>` in the sibling
  repo, ff-merges it into that repo's base branch, and bails on an uncommitted sibling tree at an
  agent boundary — the sibling is a first-class target.
- **The gate follows the sibling's own conventions.** A sibling with a `.kubecoder/project.yaml`
  gates through `kc project test` from its own root, and the driver sweeps that repo at loop tail
  the same way. **KubeCoderDeploy and Ansible carry one.** KubeCoderDeploy's is a single `root`
  project whose `test` renders both stages the way Argo CD does and asserts on the rendered objects
  (`tests/render-chart.py`), plans the Terraform against mocked providers (`tests/terraform-test.sh`),
  and generates and validates the repo's architecture artifact — two `cexec aac-tools` statements,
  so the environment declares `- use: aac-tools` beside `- use: iac`. Ansible's names four
  components: `root`, `ansible` (yamllint + ansible-lint), `terraform` (`terraform fmt -check`) and
  `architecture` (its published architecture artifact). So the driver runs a real gate on a chart or
  Ansible phase and the reviewer is told a real test state. Ansible's gate runs its tools out of a
  per-repo poetry environment in the `iac` sidecar that only its own `setup:` creates. A configured
  checkout's project setup runs at pod start
  ([../../worker/docs/setup/advisory.md](../../worker/docs/setup/advisory.md)), but that step is
  advisory: where it failed, or where the sibling is not one of the env's configured checkouts, the
  phase reports red — a missing `yamllint` — for a reason unrelated to its diff. The fix is
  `kc project setup` from that repo's root; nothing in a sibling repo is ever edited to make it go
  away.
  **DockerImages carries one too**, whose components gate their own code; its Dockerfile-only image
  directories have none, and **AnsibleSpecs carries no manifest**. For those there is no
  deterministic gate: the reviewer is told the test state is unverified, and the *phase's
  verification recipe below is the gate* — the executor runs it, the reviewer re-runs it.
- **The session still spawns in KubeCoder.** Agent definitions resolve from the invoking repo, so
  the executor's session cwd is the KubeCoder root and the dispatch names the sibling path. The
  sibling's `CLAUDE.md` is not auto-loaded — the phase's plan section points at it when its rules
  matter.

## Shaping the phases

- **One repo per phase** — never a sibling-repo edit mixed with KubeCoder code.
- **Producer first.** The sibling change that creates what the KubeCoder side consumes goes in
  the earlier phase, with the interface — exact paths, names, keys — stated in the plan where
  both phases' executors read it. The typical shape runs image, then the chart values that
  declare the paths the image exposes, then the controller change that reads them.
- **Ordering buys reviewability, not live consistency.** Nothing in a sibling repo takes effect
  until a push and a deploy, so the intermediate states between phases never run anywhere. Where
  two halves must reach the cluster in one deploy, say so in the plan's requirements rather than
  encoding it in phase order. On dev they cannot: the image reaches KubeCoderDeploy's `main` as
  Build-Main's pin commit and the chart edit as a commit of its own, and dev syncs each as it lands
  ([deploy-hazards.md](../operations/deploy-hazards.md)). A chart edit that references new image
  content — a probe path, a flag the image starts reading — is therefore pushed after the pin
  commit for that image, and the plan says so; a config key follows
  [config-key-rollout.md](../operations/config-key-rollout.md). prd takes both halves in the one
  promotion that carries them.
- Commits in a sibling repo go **straight to its `main`** on merge, **staged by name** — the
  sibling repos are working trees shared with parallel sessions. KubeCoderDeploy's `main` also moves
  with every Build-Main's pin commit.
- **A plaintext credential never enters a sibling repo.** What a phase may commit there is material
  already protected in the shape that repo uses — a password-encrypted key, a sealed blob. The
  plaintext half goes to the slice's `close-out.md` in the private spec repo, as an outstanding
  action for the operator; when the sibling cannot deploy until that action is done, `plan.md`'s
  `## Push holds` is what stops the repo being pushed ahead of it. `pvginkel/Ansible` and
  `pvginkel/AnsibleSpecs` are **public** on GitHub, so there the rule is not merely convention.

## KubeCoderDeploy: render → extract → load

The manifest's gate renders the chart and asserts on the rendered objects, and it loads each stage's
controller config too: `tests/controller-config.py` parses the stage's `kubecoder-controller-config`
ConfigMap out of the render and loads it through the controller's own `load_config` at the KubeCoder
commit the stage's pins run — the one its `kubecoderBuild` names, fetched from GitHub
([deploy-operations.md](../operations/deploy-operations.md)). That load stays on KubeCoderDeploy's
side: **no KubeCoder test reads the real `values.yaml`** — the repos are checked out independently
and the suite has deliberately never carried that dependency. Do not add one. The gate asserts
nothing about what the loaded config holds and shows nothing of what a change moved; for those a
chart edit's own verification is the recipe below, which the phase runs on top of
`kc project test`. First the render, the way that repo's own gate templates a stage — the chart's
dependency built, the Application's own name and namespace, the stage file, and the four `hook.*`
values from KubeCoderDeploy's `.kubecoder/project.yaml`:

```bash
cd /work/KubeCoderDeploy
cexec aac-tools chart-deps
cexec iac helm template kubecoder-prd chart --namespace kubecoder-prd \
  --values config/prd/values.yaml \
  --set hook.repo=https://github.com/pvginkel/KubeCoderDeploy.git,hook.revision=0123456789abcdef0123456789abcdef01234567,hook.stage=prd,hook.namespace=kubecoder-prd \
  > /tmp/render-prd.yaml
```

`helm` lives in the `iac` toolchain sidecar, not the dev container
([live-verification.md](../operations/live-verification.md)); the redirect runs in the dev
container's shell, and `/tmp` is one shared emptyDir across the dev container and every tool
sidecar (D117), so the next step reads the same file whichever container it runs in. Repeat with
`config/dev/values.yaml`, `kubecoder-dev` and `hook.stage=dev` when the change can reach either
stage.

Then parse the `kubecoder-controller-config` ConfigMap's `data['controller.yaml']` out of the
stream (filter `isinstance(d, dict)` first — it yields non-dict documents) and load it through the
controller's own parser, **from `/work/KubeCoder`**:

```bash
cd /work/KubeCoder
touch /tmp/step-ca-root.crt
cexec python env KUBECODER_STEP_CA_PROVISIONER_PASSWORD=render-check \
  KUBECODER_STEP_CA_ROOT=/tmp/step-ca-root.crt \
  uv run --package kubecoder-controller python -c '
import yaml
from kubecoder_controller.config import load_config
docs = [d for d in yaml.safe_load_all(open("/tmp/render-prd.yaml")) if isinstance(d, dict)]
cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "kubecoder-controller-config")
open("/tmp/controller.yaml", "w").write(cm["data"]["controller.yaml"])
print(load_config("/tmp/controller.yaml"))'
```

Those two variables stand in for the deployment's environment, which this one does not carry: both
stage files declare `sshd.stepCa`, and `assert_sshd_config` refuses that block without a
provisioner password and without a `KUBECODER_STEP_CA_ROOT` naming a readable file. Neither value is
read — the guard checks that the path is a readable file, nothing more — so an empty stand-in file
is enough, and a run that omits them fails on the guard rather than on the render under test. The
assignment sits behind the `cexec python` prefix on purpose: `cexec` mirrors its caller's
environment into the tool container less every `KUBECODER_*` name
([cexec-env-mirror.md](../../worker/docs/cexec-env-mirror.md)), so `env KUBECODER_…=… cexec python
uv run …` sets variables `cexec` drops, and reds on that same guard, looking exactly like a bad
render.

The gate's load is the real one: the config models forbid extra keys and validate the values they
do accept — the exposure suffix, every annotation key and value template, every `kubeconfigs` entry
— and `load_config` runs the startup guards on top, so a config a stage's controller would refuse
fails `kc project test` instead of the rollout (the guards:
[controller/docs/config/config-model.md](../../controller/docs/config/config-model.md#startup-guards)).
The recipe's load goes through whatever `/work/KubeCoder` has checked out, not the controller a
stage deploys, so it is no stand-in for that check; it is there for the loaded objects. Assert on
those, never on the YAML text. For a change that should be narrow, diff a before/after render: two
renders of one commit are identical, and the controller pod template's `deployment` and
`checksum/config` annotations move exactly when `controllerConfig` does.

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

A directory carrying a `build-matrix.json` needs that entry's `args` passed as `--build-arg`s: its
`ARG`s have no defaults, so without them the build fails on an unsubstituted value rather than on
anything the change did.

Nothing is pushed, no tag moves, and no image is left behind to inspect — the build runs in a
builder container this one cannot read into. That proves the Dockerfile is well-formed and that every
step still resolves; comparing its step and package set against a baseline build of the unmodified
image is what shows the intended thing changed. Past that, a build shows what the Dockerfile
**asserts**: a closing `RUN` that fails the build is how a claim the catalog entry rests on becomes
witnessed rather than assumed, and it reaches even what the image deliberately does *not* bake — a
`find`/`diff` of the home across the step is what an overlay's masking rests on.

What no build shows is what an edit to a **base** image gives its children: `FROM
registry:5000/<base>:latest` resolves to the *published* base, so a child built here does not yet
carry what the base's edit added. Read that off the base's own package list rather than chasing it
in the child, and never restore a removed line to make a build green.

A build step also runs as the image's own `USER`, not as the pod's uid, and nothing in a build
reaches a composed pod at all — so what the catalog entry, the exec daemon and the mounted home make
of the image is not a build's to answer. That runtime confirmation lands in the test phase's live
checks.

Record which checks ran, and say plainly when a build was genuinely infeasible — never skip it
silently.

`/work/Ansible` and `/work/AnsibleSpecs` carry no verification recipe of their own; everything above
applies unchanged. Where a phase's change is prose only, there is nothing runnable to offer and
saying so **is** the recipe: name the reads that stand in for a command — the claims checked against
the file they are about, and the sibling pages they have to agree with — rather than inventing a
command to look gated.
