# Pipeline dependencies — what building, deploying and testing need

What it takes to *build* KubeCoder, *deploy* it and *run its tests* — kept separate from what it
takes to **run** it ([../platform/dependencies.md](../platform/dependencies.md)). Nothing on this
page is needed by a running deployment: an installer who takes prebuilt images needs none of it, and
a fork that swaps the whole CI system changes nothing the product does. What each gate checks is
[ci-gates.md](ci-gates.md).

## Build and deploy

| Dependency | Category | Where |
| --- | --- | --- |
| Jenkins — `Jenkinsfile` is the job `Build-Main`, and `Jenkinsfile.architecture` a job of its own | Pluggable, seam: aspirational | the two files |
| A shared Groovy library defined outside this repo, so the pipeline is not readable from this checkout alone: it composes the agent pod, builds an image and commits the pins | Required by the Jenkins path | each file's `library identifier` directive; `podYaml`, `helmCharts.kaniko2`, `cicd.writeVersionPins` |
| Agent pod templates `jenkins-agent` and `kaniko`, plus the `k8s` and `modern-app-toolchain` containers the library's `podYaml` supplies | Required by the Jenkins path | `Jenkinsfile`'s `agent` (`inheritFrom`; `podYaml`'s `templates`) |
| The image the Go stages run in, which is the one the local `go` sidecar runs; it must carry tmux, `jq`, `curl` and a C compiler, and a new build of it reaches CI ungated | Required by the Jenkins path | `Jenkinsfile`'s `agent`, the `golang` entry of `podYaml`'s `images` |
| kaniko — all ten image builds, daemonless, in-cluster | Pluggable, seam: aspirational | `Jenkinsfile`'s `helmCharts.kaniko2` calls (the `stage('Build kubecoder-* image')` blocks) |
| The deploy repository — its own chart, each stage's configuration, and the pins Build-Main commits to its `main`. What rolls that commit onto a cluster, and the promotion that retags a build's images for production without a rebuild, are described there | Required by the deploy path | `Jenkinsfile`'s `stage('Write image pins')` (`cicd.writeVersionPins`) |
| A pushable OCI registry the cluster can pull from | Required | chart `images.*` values |
| Egress to the public registries the image bases come from — `docker.io`, and `ghcr.io` for `uv` | Required | every `Dockerfile`'s `FROM`; the pins are below |
| Egress to `update.code.visualstudio.com` — the tunnel-reclaim image fetches the latest stable `code` CLI there on every build, unpinned, so each build takes whatever release is current | Required | `tunnel-reclaim/Dockerfile`'s CLI download step |
| Egress for what the builds themselves fetch — Debian's and Alpine's package repositories, PyPI and the Go module proxy, and smallstep's package repository for the controller's `step` | Required | the Dockerfiles' install steps |
| GitHub — the push to `main` is the only build trigger | Required by the Jenkins path | `Jenkinsfile`'s `triggers` block |
| The devlock — a cooperative `flock` lease serialising the sessions that roll `kubecoder@dev` (D179) | Required by the run loop | `.aiworkflowrc`'s `[devlock]` `lease` key, a path in the spec repository |
| The scan before a push, for secrets and for names that must not become public. It builds its two scanners, gitleaks and trufflehog, from source in the `go` container the first time, and keeps them in the home every environment shares | Required by the run loop | `.aiworkflowrc`'s `[delivery]` table; the scan itself is the deploy repository's `scripts/scan-push.py` ([slice-test-plan.md](slice-test-plan.md)) |
| HelmCharts, the public repository of the chart that anyone else installs. No build here reads it; its own gate needs a checkout of this repository beside it, whose code loads what the chart renders | Required by a slice that changes that chart | `.kubecoder/config.yaml`'s `repos:` |
| An architecture validator — validates the hand-authored model and archives it; builds and deploys nothing | Optional | `Jenkinsfile.architecture`'s `stage('Validate architecture')`, whose `architectureProducer` steps do both |

## Pinned toolchains

A pin here fails the build rather than drifting; moving one is a deliberate edit with the gate
re-checked against the new version.

| Tool | Pin | Where |
| --- | --- | --- |
| Go | `1.26.0` — the module's language version. The Go stage's toolchain is not pinned here: it floats with the shared image above | `worker/go.mod`'s `go` directive |
| Python | `>=3.13`, driven by uv | every `pyproject.toml` `requires-python` |
| The Python images' base | `python:3.14-slim` — the interpreter those images actually run, above the workspace floor rather than equal to it | `controller/Dockerfile`'s `FROM`, `bot/Dockerfile`'s `FROM`, `mcp-server/Dockerfile`'s `FROM`, `tunnel-reclaim/Dockerfile`'s `FROM`, `manual/Dockerfile`'s `FROM` (build stage) |
| `uv` | `ghcr.io/astral-sh/uv:0.12.5`, copied in from its own image because that base carries none | the same five Dockerfiles, one `COPY --from` each |
| Node | `node:24-bookworm`, plus the library's `modern-app-toolchain` container | `Jenkinsfile`'s `agent`: `podYaml`'s `node:24-bookworm` image and its `modern-app-toolchain` template |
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
([slice-test-plan.md](slice-test-plan.md)). That step needs the whole platform: a node, the share, a
registry, a chart, and a build that has been rolled. A slice that changes HelmCharts' chart, its
install steps or what the chart installs by default needs a second machine in the same step, a clean
test VM on which the install page is run and taken off again. Nothing else in the development loop
needs either.

## Where this is heading

Jenkins is the **operator's implementation**, not the project's: the pipeline moves to GitHub
Actions when the project goes public, and nothing in the product changes when it does. The live
check is the last piece still bound to the operator's deployment — it moves once isolated CI exists,
which means a fresh VM that follows HelmCharts' install page by itself, the six suites and one live
check against it ([k3s-deployment.md](k3s-deployment.md)). The chart and the page are there, apart from
any deployment, and a session can try them on the test VM by hand; what is missing is the job that does
so for every build.
