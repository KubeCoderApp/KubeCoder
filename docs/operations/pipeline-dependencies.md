# Pipeline dependencies — what building, deploying and testing need

What it takes to *build* KubeCoder, *deploy* it and *run its tests* — kept separate from what it
takes to **run** it ([../platform/dependencies.md](../platform/dependencies.md)). Nothing on this
page is needed by a running deployment: an installer who takes prebuilt images needs none of it, and
a fork that swaps the whole CI system changes nothing the product does. What each gate checks is
[ci-gates.md](ci-gates.md); how a build reaches a cluster is
[deploy-operations.md](deploy-operations.md).

## Build and deploy

| Dependency | Category | Where |
| --- | --- | --- |
| Jenkins (`jenkins.webathome.org`) — `KubeCoder/Build-Main`, `KubeCoder/Promote-PRD`, `DockerImages`, `AaC/*` | Pluggable, seam: aspirational — homelab-bound | `Jenkinsfile`, KubeCoderDeploy's `Jenkinsfile.promote` |
| `JenkinsPipelineUtils` — a shared Groovy library defined outside every repo, so the pipeline is not readable from any checkout | Required by the Jenkins path — homelab-bound | `Jenkinsfile`'s `library identifier` directive |
| Agent pod templates `jenkins-agent kaniko`, plus the `k8s` and `modern-app-toolchain` sidecars the library's `podYaml` supplies | Required by the Jenkins path — homelab-bound | `Jenkinsfile`'s `agent` (`inheritFrom`; `podYaml`'s `templates`) |
| `registry:5000/kube-coder-go-toolchain:latest` — the image the Go stage runs, the one the local `go` sidecar runs; it must carry tmux, `jq`, `curl` and a C compiler, and a `DockerImages` build of it reaches CI ungated | Required by the Jenkins path — built in `/work/DockerImages` | `Jenkinsfile`'s `agent`, the `golang` entry of `podYaml`'s `images` |
| kaniko — all nine image builds, daemonless, in-cluster | Pluggable, seam: aspirational | `Jenkinsfile`'s `helmCharts.kaniko2` calls (the `stage('Build kubecoder-* image')` blocks) |
| `crane` on the promotion agent — `Promote-PRD` retags each pinned `dev-<n>` as `prd-<n>` and rebuilds nothing | Required by the promotion path | KubeCoderDeploy's `Jenkinsfile.promote`, its `crane --insecure tag` call |
| KubeCoderDeploy (`pvginkel/KubeCoderDeploy`) — the chart, each stage's values and Terraform, and the pins Build-Main commits to its `main` | Required by the deploy path — homelab-bound | `Jenkinsfile`'s `stage('Write image pins')` (`cicd.writeVersionPins`) |
| A pushable OCI registry the cluster can pull from | Required | chart `images.*` values |
| Egress to the public registries the image bases come from — `docker.io`, and `ghcr.io` for `uv` | Required | every `Dockerfile`'s `FROM`; the pins are below |
| Egress to `update.code.visualstudio.com` — the tunnel-reclaim image fetches the latest stable `code` CLI there on every build, unpinned, so each build takes whatever release is current | Required | `tunnel-reclaim/Dockerfile`'s CLI download step |
| Argo CD on the prd cluster — auto-syncs `kubecoder-dev` from KubeCoderDeploy's `main` and `kubecoder-prd` from its `prd` branch, told of a push by the repository's webhook; its PreSync hook applies the stage's Terraform, with state in `pvginkel/TerraformState` under sops+age | Required by the deploy path — homelab-bound | KubeCoderDeploy's `chart/templates/tf-presync-hook.yaml` and `terraform/webhook.tf`; `/work/Ansible/docs/runbooks/argocd.md` |
| GitHub — the push to `main` is the only build trigger | Required by the Jenkins path | [deploy-operations.md](deploy-operations.md) |
| The devlock — a cooperative `flock` lease serialising the sessions that roll `kubecoder@dev` (D179) | Required by the run loop | `../KubeCoderSpecs/scripts/devlock.sh`, `.aiworkflowrc`'s `[devlock]` `lease` key |
| `track_build.py` — waits for a pushed build, with `$JENKINS_TOKEN`, then for Argo CD to roll the deploy commit it pushed; with `--deploy`, for Argo CD to roll a KubeCoderDeploy `main` commit no build pushed, reading no Jenkins. Argo CD is read with the default `~/.kube/config`, git with the `/work/KubeCoderDeploy` clone | Optional | `/work/DockerImages/kube-coder-dev-local-home/track_build.py`, which reaches `PATH` through that image |
| The architecture validator (`architecture.webathome.org`) — validates the hand-authored model and archives it; builds and deploys nothing | Optional — homelab-bound | `Jenkinsfile.architecture`'s `stage('Validate architecture')`, whose `architectureProducer` steps run `arch-validate` in the `aac-tools` container and archive the model |

## Pinned toolchains

A pin here fails the build rather than drifting; moving one is a deliberate edit with the gate
re-checked against the new version.

| Tool | Pin | Where |
| --- | --- | --- |
| Go | `1.26.0` — the module's language version. The Go stage's toolchain is not pinned here: it floats with the shared image above | `worker/go.mod`'s `go` directive |
| Python | `>=3.13`, driven by uv | every `pyproject.toml` `requires-python` |
| The Python images' base | `python:3.14-slim` — the interpreter those images actually run, above the workspace floor rather than equal to it | `controller/Dockerfile`'s `FROM`, `bot/Dockerfile`'s `FROM`, `mcp-server/Dockerfile`'s `FROM`, `tunnel-reclaim/Dockerfile`'s `FROM`, `manual/Dockerfile`'s `FROM` (build stage) |
| `uv` | `ghcr.io/astral-sh/uv:0.12.5`, copied in from its own image because that base carries none | the same five Dockerfiles, one `COPY --from` each |
| Node | `node:24-bookworm`, plus the library's `modern-app-toolchain` container (`registry:5000/kube-coder-modern-app-toolchain:node-24`) | `Jenkinsfile`'s `agent`: `podYaml`'s `node:24-bookworm` image and its `modern-app-toolchain` template |
| `go-jsonschema` | `v0.22.0` — the contracts drift gate's generator | `Jenkinsfile`'s `go install github.com/atombender/go-jsonschema` step |

## What each test suite needs

**No suite needs a cluster, a network or a running KubeCoder.** Every boundary is faked at the
seam the component owns, so the whole set runs in a sandbox.

| Suite | Needs | Boundary treatment |
| --- | --- | --- |
| controller | Python ≥3.13 venv + a tmpdir | `FakeCoreV1` for the Kubernetes API (`controller/src/kubecoder_controller/testing.py`'s `FakeCoreV1`), `httpx.MockTransport` for HTTP, recording fakes for git and `step` |
| bot | the controller package (a dev-group dependency) | the real controller ASGI app in-process over `httpx.ASGITransport` on `FakeCoreV1` (`bot/tests/test_controller_app_crossapp.py`'s `_drive`); the Telegram transport faked |
| mcp-server | — | the real MCP SDK over an in-memory session and ASGI transport (`mcp-server/tests/conftest.py`'s `mcp_session`, `http_mcp_session`) |
| vscode-extension | `npm install` | a real local HTTP server per test (`vscode-extension/test/controller.test.ts`'s `startServer`) |
| vscode-desktop | `npm install` | a real local HTTP server per test (`vscode-desktop/test/controller.test.ts`'s `startServer`), the VS Code host API faked (`vscode-desktop/test/support/fake-vscode.ts`) |
| worker | **a real `tmux` and a real `git` on PATH** | everything else faked; the real-binary packages carry no skip guard, so a missing binary fails the suite rather than skipping it ([../conventions/real-implementation-testing.md](../conventions/real-implementation-testing.md)) |

kaniko is never executed by a suite; the image-builder tests drive the daemon's protocol, not a
build.

## The one non-isolated step

The run loop's test phase ends with **live checks against `kubecoder@dev`** — the verification items
the sandbox suites cannot prove, run against a real rolled instance
([slice-test-plan.md](slice-test-plan.md)). That step needs the whole platform: the node, the share,
the registry, the chart, a Jenkins build and Argo CD's sync of it. It is the only part of the
development loop that does.

## Where this is heading

Jenkins is the **operator's implementation**, not the project's: the pipeline moves to GitHub Actions
when the project goes public, and nothing in the product changes when it does. The live check is the
last piece still bound to the operator's deployment — it moves once isolated CI exists, which means
a Proxmox-provisioned VM running a full single-node k3s deployment of the chart, the six suites and
one live check against it ([k3s-deployment.md](k3s-deployment.md)). The chart lives in
KubeCoderDeploy today, beside this deployment's own stage configuration, and a chart this repo ships
is what unblocks that.
