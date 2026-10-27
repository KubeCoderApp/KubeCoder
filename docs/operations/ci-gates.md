# CI gates — what `Build-Main` checks before it builds an image

`Jenkinsfile` runs its gates ahead of the nine kaniko image builds, then writes the build's pins. Every
one of them fails the build *before* anything is tagged or rolled, so a red `KubeCoder/Build-Main`
never leaves a half-published image behind. Two more checks ride inside the image builds themselves.
The pipeline around them is [deploy-operations.md](deploy-operations.md).

`Validate contracts` runs first, alone. The other gates then run as **three lanes in parallel**, one
per toolchain container, under one `Check components` stage: the Python workspace (`Lint (Python)`,
`Test root`), the Go worker module (`Lint (worker)`, `Build worker`, `Test worker`,
`Validate CLI reference`) and the two VS Code extensions (each one's suite, then its packaging).
Within a lane the stages run in order; the image builds start once all three lanes are done. Running
them side by side is safe only because **no lane reads a file another lane writes**: a gate that
starts sharing a file across lanes moves ahead of them, as `Validate contracts` did, or into the
same lane. A red lane does not abort the other two, so one build reports every gate.

## Validate contracts — the generated projections must be committed

`packages/kubecoder-contracts` is the Python source of truth, and three committed trees are derived
from it: the worker's Go contracts (`worker/internal/contracts/contracts.schema.json`, the golden
fixtures and `contracts_gen.go` — D067,
[go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)) and the TypeScript wire
declarations under each of the two VS Code extensions,
`vscode-extension/contracts/contracts.d.ts` and `vscode-desktop/contracts/contracts.d.ts` — one
projection, emitted byte-identically into both (D223,
[typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). One emitter
run writes the Python side of all three; the gate re-emits, re-derives and fails on any difference:

```
uv sync --all-packages --frozen
uv run --no-sync python -m tools.contracts_codegen
npm --prefix vscode-extension ci
npm --prefix vscode-extension run typecheck
npm --prefix vscode-desktop ci
npm --prefix vscode-desktop run typecheck
go install github.com/atombender/go-jsonschema@v0.22.0
tmp=$(mktemp -d)
go-jsonschema --only-models --tags json -p contracts -o "$tmp/contracts_gen.go" internal/contracts/contracts.schema.json
diff -u internal/contracts/contracts_gen.go "$tmp/contracts_gen.go"
test -z "$(gofmt -l internal/contracts)"
go vet ./internal/contracts/... && go test ./internal/contracts/...
```

**Nothing in the tree is staged or overwritten**: the pinned generator writes to a temp path and
`diff`'s exit code is the whole signal. Composing the re-emit with it is what makes the check
transitive — the generator reads the freshly emitted schema, so a Python model change whose
`contracts_gen.go` was never regenerated fails here.

**It runs alone, ahead of the lanes**, because the re-emit rewrites in place files all three lanes
read: the root suite's drift mirror, the Go contracts package and both extensions' compiles. A lane
started beside it could read a half-written file. The `uv sync` at its head is the Python lane's
environment too.

**This gate's `tsc` steps compile the just-emitted declarations**, not the committed copies, because
the re-emit ran first in the same container — so regeneration and compile-proof go red together,
before any image is built. That container (`modern-app-toolchain`, the library's
`kube-coder-modern-app-toolchain:node-24` image) carries Node and npm, and this stage
runs each extension's `npm ci` itself: the two subprojects share no `node_modules`. Those installs
are also what put `tsc` in the pod workspace for the two suite stages below, which every container
in the pod shares — so this stage has to keep running first. Each suite stage is followed by its
extension's packaging stage, and each packaging script does an `npm ci` of its own; what this gate
provides is what the **suites** run on.

**Only what the two closures reach trips this gate, not every contract change.** The Go projection is
scoped to `ROOT_MODELS` in `tools/contracts_codegen/__main__.py` — the worker REST / input / SSE root
models — plus `ProblemType`, merged in separately because `Problem.type` is typed `str` and so is
unreachable transitively. The TypeScript projection has twenty-two roots of its own
(`TS_ROOT_MODELS`) and emits their full closure, which reaches most of surface ① — shapes the Go side
never sees: `Environment`, `EnvStatus`, `PortType`, `EnvironmentGone`, `EnvironmentSessions`,
`Timer`, `TimerGone`, `CapacityView`, the
repo-discovery and enrollment bodies and the list envelopes (`EnvironmentListResponse` and the
generic `ListResponse[T]`) all produce a `.d.ts` diff and zero Go diff. The fleet stream's
`AgentNotification` and `PendingClientEnrollment`, and the usage models `GET /usage` and the `usage`
frame carry, are in neither closure and produce no diff at all — note that surface ③'s similarly named `AgentNotificationForward` **is** a Go root
and does.

**The root pytest suite mirrors the front half of this gate**, so drift that reaches an emitted
artifact or a projection field name reds where the model was edited rather than on the push: it
byte-compares the Go artifacts and the TypeScript declarations, and checks `contracts_gen.go` for
field correspondence only. What that run cannot do — execute the pinned generator, the `gofmt` /
`go vet` / `go test` passes over the Go package, or either `tsc` — lives in the `worker`,
`vscode-extension` and `vscode-desktop` components' own `test:` steps, which is where
`kc project test` reproduces this stage
([go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md),
[typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). Drift that
never reaches a field name — a changed type, an `omitempty` tag, an enum value — passes the mirror
and bounces here instead. **After a contracts change inside either closure, regenerate and commit
before pushing**: reproduce the commands above locally first.

## Lint (Python), then Test root — the linters and the Python suite

```
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest -n 4
```

All three run in the environment `Validate contracts` synced with `uv sync --all-packages --frozen`.
`--all-packages` is load-bearing: the workspace root is `package = false`, so a plain `uv sync`
installs only the root dev group (pytest/ruff) and none of the members or their dependencies.
`--no-sync` on each `uv run` keeps that full environment — a re-sync would prune it back
([uv-workspace.md](../conventions/uv-workspace.md)).

**The suite runs on four pytest-xdist workers**, here and in the root project's `kc project test`,
so a test must not depend on running alone in its process or after another test. Four is where the
gain flattens — in a dev environment the suite took 142 s serially, 65 s on four workers and 57 s on
eight — and each worker takes a core from the node the pod shares with the worker lane's
`go test -race` and with other builds.

## Test vscode-extension, then build extension.vsix

`npm --prefix vscode-extension test`, then `worker/scripts/package-extension.sh 0.0.${BUILD_NUMBER}`
followed by `test -s worker/build/extension.vsix`. The suite step compiles the subproject and runs
the compiled tests ([compile.md](../../vscode-extension/docs/compile.md)) using the `tsc` the gate
above installed, so a compile error or a red test fails the build without first paying for the
packaging script's own `npm ci`. The packaging step compiles too — `vsce` fires the manifest's
`vscode:prepublish` hook — so the artifact is built here rather than copied off the working tree.
`Build extension.vsix` runs **before** the `kubecoder-vsix` image build, because
`vscode-extension/Dockerfile` `COPY`s the staged vsix to that image's root — the worker locates it at
runtime relative to its own executable rather than embedding it, and the worker image carries no
vsix at all. CI stamps the version from the
build number so every image carries a distinct, upgrade-triggering VSIX while repeat installs from
one image stay a no-op. The staged vsix is gitignored but rides into the kaniko context, which reads
the working tree rather than a git archive.

## Test vscode-desktop, then build kubecoder-desktop.vsix

`npm --prefix vscode-desktop test`, then `vscode-desktop/scripts/package-extension.sh
0.0.${BUILD_NUMBER}` followed by `test -s vscode-desktop/build/kubecoder-desktop.vsix`. The shape is
the two stages above — the suite compiles and runs out of the compiled tree on the `tsc` the drift gate
installed, the packaging step compiles again through `vscode:prepublish`, and the version is stamped
from the build number so every build publishes a distinct, upgrade-triggering version for the
extension's own self-update to find
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)).

What differs is which image consumes the artifact. `Build kubecoder-desktop.vsix` must stay ahead of the
**`kubecoder-manual`** build, not the vsix one: that image `COPY`s `vscode-desktop/build/` into its
nginx root, where the pod ingress routes `/desktop/`. A Jenkins workspace persists between builds,
so packaging afterwards would publish the *previous* build's artifacts rather than failing — which
is why the ordering is stated at the stage and not left to the stage list.

## Lint, build and test the whole Go worker module

`Lint (worker)` runs `gofmt -l .`, which must print nothing, and `go vet ./...`. `Build worker` then
runs `go build ./...`, and `Test worker` runs `tmux -V` and `go test -race ./...`. The whole lane runs
under `GOFLAGS=-buildvcs=false`, set once on its `Check worker` stage.

tmux is a **test dependency** of `Test worker`, not a convenience: several of the worker's packages
drive a real tmux binary and carry no skip guard, so a stage whose container cannot run one fails the
build instead of going green having skipped exactly that coverage
([real-implementation-testing.md](../conventions/real-implementation-testing.md)). The stage installs
nothing — the requirement rides on the container, which must carry tmux, and a C compiler for the
cgo that `-race` builds against.

The `claude` the worker's launcher and headless engine spawn asks nothing of the container: the suite
**builds** its own from `cmd/claude-shim`, lazily, behind each consuming package's `TestMain`, and
puts it on the test process's `PATH` — so nothing has to be installed for it and no test skips itself
for a missing `claude`
([worker/docs/claude-shim/in-the-suite.md](../../worker/docs/claude-shim/in-the-suite.md)).

What that shim then runs does add to the container, and on the same terms as tmux: the launch tests
plant the worker's **own** SessionStart hook script and the shim executes it, so `jq` and `curl` —
the two binaries that script pipes a report through — are test dependencies of this stage too, with
no skip guard behind them.

**The `golang` container runs the image the local `go` toolchain sidecar runs**, named in this repo's
`Jenkinsfile` as `registry:5000/kube-coder-go-toolchain:latest` and pulled `Always`, as the library's
`podYaml` pulls every container it renders.
One image across both homes is what makes a CI-only failure in the Go suite reproducible on a
workstation rather than only arguable: the suite drives one tmux, not two whose versions can diverge,
and the worker's real-tmux helper carries timing guards written against the tmux it actually meets
([../../worker/docs/testing.md](../../worker/docs/testing.md)). The image floats on `:latest`, as the
sidecar's does, which is what makes the pull policy load-bearing — under `IfNotPresent` a node's
cached layer would reopen the gap silently. `tmux -V` is not a gate: it records in the build log
which tmux the real-tmux suite ran against, so a version move in the shared image reads as itself
rather than as a flake.

**The `golang` container declares its own share** — 2 CPU / 2Gi requested, 4 CPU / 4Gi limit — in
this repo's `Jenkinsfile` rather than inheriting from the `jenkins-agent kaniko` pod template, which
lives outside this repository. The CPU *limit* is the load-bearing half: `go test`'s default `-p`,
which bounds how many test binaries run at once, is the go command's own `GOMAXPROCS`, and the go
command folds the container's cgroup CPU quota into that default. So the declared limit rather than
the agent node's core count is what decides how many of the worker's packages contend — and several
of them drive real tmux servers while they do.

The VCS stamping is disabled because the workspace is owned by a
different uid than the build user, so git refuses it as dubious ownership and the `cmd/worker` main
package would fail to build.

## Validate CLI reference — the manual's `kc` pages are generated

`manual/docs/reference/cli/` is one page per cobra command, each the command's own `--help` output
captured verbatim. `go test ./cmd/worker -run TestCLIReference -update` regenerates it in place,
then `git add -A -- manual/docs/reference/cli` and `git diff --cached --exit-code` over that path.
**Staging before the diff is load-bearing here**: a plain `git diff` ignores untracked files, so a
new command's page the author forgot to commit would slip it. It runs after `Test worker` — the same test
binary regenerates the pages, so a broken tree fails there first with a better message — and before
the image builds, because the `kubecoder-manual` image bakes these pages and a stale one must not
reach it.

## Two checks that ride inside image builds

- **`mkdocs build --strict`** runs in the `kubecoder-manual` image build and is the *only* gate the
  manual's pages get: a broken internal link, a nav entry pointing at a missing page, or a page
  missing from the nav fails there. No `Test root` check renders a page — the MkDocs toolchain is
  the `manual` dependency group, deliberately outside `uv sync --all-packages`
  ([operator-manual.md](../conventions/operator-manual.md)). What `Test root` does cover under
  `manual/` is the image's start-time origin substitution, whose suite is a `testpaths` entry like
  any other. That image's `COPY` of `vscode-desktop/build/` is a second, cruder check on the same
  build: it fails outright where the desktop packaging stage did not run.
- **`nginx -t`** runs in the `kubecoder-ingress` image build, and in the `kubecoder-manual` one.
  It is a *syntax* check only and cannot see the load-bearing 3900s `proxy_read_timeout` that keeps
  long `kc project` commands and held `wait=ready|settled` calls from 504ing, nor whether a route
  reaches anything; those are only
  provable against a live instance ([controller-ingress.md](../platform/controller-ingress.md)).

## The architecture pipeline is separate

`Jenkinsfile.architecture` (the `AaC/*` jobs) validates the hand-authored
`docs/architecture/kubecoder.yaml` against the schema service and archives it for the federation to
collect. It builds and deploys nothing, and is deliberately separate so the model can be validated
without a deploy.
