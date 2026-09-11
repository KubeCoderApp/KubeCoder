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
| Jenkins (`jenkins.webathome.org`) — `KubeCoder/Build-Main`, `KubeCoder/Deploy-PRD`, `IaC/HelmCharts`, `DockerImages`, `AaC/*` | Pluggable, seam: aspirational — homelab-bound | `Jenkinsfile`, `Jenkinsfile.deploy-prd` |
| `JenkinsPipelineUtils` — a shared Groovy library defined outside every repo, so the pipeline is not readable from any checkout | Required by the Jenkins path — homelab-bound | `Jenkinsfile`'s `library identifier` directive |
| Agent pod templates `jenkins-agent kaniko`, plus the `k8s` and `modern-app-dev` container templates the library supplies | Required by the Jenkins path — homelab-bound | `Jenkinsfile`'s `podTemplate` (`containerTemplates.k8s`, `containerTemplates.modern_app_dev`) |
| `registry:5000/kube-coder-go-toolchain:latest` — the image the Go stage runs, the one the local `go` sidecar runs; it must carry tmux, `jq`, `curl` and a C compiler, and a `DockerImages` build of it reaches CI ungated | Required by the Jenkins path — built in `/work/DockerImages` | `Jenkinsfile`'s `golang` `containerTemplate` |
| kaniko — all eight image builds, daemonless, in-cluster | Pluggable, seam: aspirational | `Jenkinsfile`'s `helmCharts.kaniko` calls (the `stage('Build kubecoder-*')` blocks) |
| `crane` on the promotion agent — `Deploy-PRD` retags dev digests and rebuilds nothing | Required by the promotion path | `Jenkinsfile.deploy-prd`'s `crane --insecure tag` calls |
| A pushable OCI registry the cluster can pull from | Required | chart `images.*` values |
| Egress to the public registries the image bases come from — `docker.io`, and `ghcr.io` for `uv` | Required | every `Dockerfile`'s `FROM`; the pins are below |
| The HelmCharts deploy CLI — `poetry run deploy`: Terraform → `helm upgrade --install` → Terraform | Required by the chart-side path — homelab-bound | `/work/HelmCharts/tools/deploy/` |
| `terraform-backend-git` on `127.0.0.1:6061`, backed by `pvginkel/TerraformState` with sops+age | Required by that CLI — homelab-bound | `/work/HelmCharts/scripts/tf-backend.sh` |
| `microk8s helm` where the binary exists, plain `helm` otherwise | Optional — homelab-bound | `/work/HelmCharts/tools/deploy/deploy_cli/helmops.py`'s `_helm` |
| GitHub — the push to `main` is the only build trigger | Required by the Jenkins path | [deploy-operations.md](deploy-operations.md) |
| The devlock — a cooperative `flock` lease serialising the sessions that roll `kubecoder@dev` (D179) | Required by the run loop | `../KubeCoderSpecs/scripts/devlock.sh`, `.aiworkflowrc`'s `[devlock]` `lease` key |
| `track_build.py` + `$JENKINS_TOKEN` — waits for a pushed build and the pipeline it triggers | Optional | `/work/DockerImages/kube-coder-dev-local-home/track_build.py`, which reaches `PATH` through that image |
| The architecture validator (`architecture.webathome.org`) — validates the hand-authored model and archives it; builds and deploys nothing | Optional — homelab-bound | `Jenkinsfile.architecture`'s `stage('Architecture')`, `scripts/arch-validate.py` |

## Pinned toolchains

A pin here fails the build rather than drifting; moving one is a deliberate edit with the gate
re-checked against the new version.

| Tool | Pin | Where |
| --- | --- | --- |
| Go | `1.26.0` — the module's language version. The Go stage's toolchain is not pinned here: it floats with the shared image above | `worker/go.mod`'s `go` directive |
| Python | `>=3.13`, driven by uv | every `pyproject.toml` `requires-python` |
| The Python images' base | `python:3.14-slim` — the interpreter those images actually run, above the workspace floor rather than equal to it | `controller/Dockerfile`'s `FROM`, `bot/Dockerfile`'s `FROM`, `mcp-server/Dockerfile`'s `FROM`, `manual/Dockerfile`'s `FROM` (build stage) |
| `uv` | `ghcr.io/astral-sh/uv:0.12.5`, copied in from its own image because that base carries none | the same four Dockerfiles, one `COPY --from` each |
| Node | `node:24-bookworm`, plus the library's `modern-app-dev` container | `Jenkinsfile`'s `node` `containerTemplate` |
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
the registry, the chart and a Jenkins build. It is the only part of the development loop that does.

## Where this is heading

Jenkins is the **operator's implementation**, not the project's: the pipeline moves to GitHub Actions
when the project goes public, and nothing in the product changes when it does. The live check is the
last piece still bound to `/work/HelmCharts` — it moves once isolated CI exists, which means a
Proxmox-provisioned VM running a full single-node k3s deployment of the chart, the six suites and
one live check against it ([k3s-deployment.md](k3s-deployment.md)). The chart lives in HelmCharts
today, and bringing it into this repo is what unblocks that.
