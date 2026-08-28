# CI gates — what `Build-Main` checks before it builds an image

`Jenkinsfile` runs five gates ahead of the seven kaniko image builds, then triggers the deploy. Every
one of them fails the build *before* anything is tagged or rolled, so a red `KubeCoder/Build-Main`
never leaves a half-published image behind. Two more checks ride inside the image builds themselves.
The pipeline around them is [deploy-operations.md](deploy-operations.md).

## Validate — lint and the Python suite

```
uv sync --all-packages --frozen
uv run --no-sync ruff check .
uv run --no-sync pytest
```

`--all-packages` is load-bearing: the workspace root is `package = false`, so a plain `uv sync`
installs only the root dev group (pytest/ruff) and none of the members or their dependencies.
`--no-sync` on each `uv run` keeps that full environment — a re-sync would prune it back
([uv-workspace.md](../conventions/uv-workspace.md)).

## Contracts drift gate — the generated projections must be committed

`packages/kubecoder-contracts` is the Python source of truth, and two committed trees are derived
from it: the worker's Go contracts (`worker/internal/contracts/contracts.schema.json`, the golden
fixtures and `contracts_gen.go` — D067,
[go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)) and the VS Code extension's
TypeScript wire declarations (`vscode-extension/contracts/contracts.d.ts` — D223,
[typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). One emitter
run writes the Python side of both; the gate re-emits, re-derives and fails on any difference:

```
uv run --no-sync python -m tools.contracts_codegen
npm --prefix vscode-extension ci
npm --prefix vscode-extension run typecheck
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

**This gate's `tsc` step compiles the just-emitted declarations**, not the committed copy, because
the re-emit ran first in the same container — so regeneration and compile-proof go red together,
before any image is built. That container (`modern-app-dev`) carries Node and npm, and this stage
runs the extension's `npm ci` itself. That install is also what puts `tsc` in the pod workspace for
the stage below, which every container in the pod shares — so this stage has to keep running first.

**Only what the two closures reach trips this gate, not every contract change.** The Go projection is
scoped to `ROOT_MODELS` in `tools/contracts_codegen/__main__.py` — the worker REST / input / SSE root
models — plus `ProblemType`, merged in separately because `Problem.type` is typed `str` and so is
unreachable transitively. The TypeScript projection has five roots of its own (`TS_ROOT_MODELS`) and
emits their full closure, which reaches controller-side shapes the Go side never sees: `Environment`,
`EnvStatus` and `PortType` produce a `.d.ts` diff and zero Go diff. The fleet stream's
`EnvironmentGone`, `AgentNotification` and `PendingClientEnrollment` are in neither closure and
produce no diff at all — note that surface ③'s similarly named `AgentNotificationForward` **is** a Go
root and does.

**The root pytest suite mirrors the front half of this gate**, so drift that reaches an emitted
artifact or a projection field name reds where the model was edited rather than on the push: it
byte-compares the Go artifacts and the TypeScript declarations, and checks `contracts_gen.go` for
field correspondence only. What that run cannot do — execute the pinned generator, the `gofmt` /
`go vet` / `go test` passes over the Go package, or `tsc` — lives in the `worker` and
`vscode-extension` components' own `test:` steps, which is where `kc project test` reproduces this
stage ([go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md),
[typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). Drift that
never reaches a field name — a changed type, an `omitempty` tag, an enum value — passes the mirror
and bounces here instead. **After a contracts change inside either closure, regenerate and commit
before pushing**: reproduce the commands above locally first.

## Test and package the VS Code extension

`npm --prefix vscode-extension test`, then `worker/scripts/package-extension.sh 0.0.${BUILD_NUMBER}`
followed by `test -s worker/build/extension.vsix`. The suite step compiles the subproject and runs
the compiled tests ([compile.md](../../vscode-extension/docs/compile.md)) using the `tsc` the gate
above installed, so a compile error or a red test fails the build without first paying for the
packaging script's own `npm ci`. The packaging step compiles too — `vsce` fires the manifest's
`vscode:prepublish` hook — so the artifact is built here rather than copied off the working tree.
The stage runs **before** the `kubecoder-vsix` image build, because
`vscode-extension/Dockerfile` `COPY`s the staged vsix to that image's root — the worker locates it at
runtime relative to its own executable rather than embedding it, and the worker image carries no
vsix at all. CI stamps the version from the
build number so every image carries a distinct, upgrade-triggering VSIX while repeat installs from
one image stay a no-op. The staged vsix is gitignored but rides into the kaniko context, which reads
the working tree rather than a git archive.

## Build and test the whole Go worker module

`apt-get install -y --no-install-recommends tmux=3.3a-3` followed by `tmux -V`, then `gofmt -l .`
empty, then `go build ./... && go vet ./... && go test -race ./...` under `GOFLAGS=-buildvcs=false`.

tmux is a **test dependency** of this stage, not a convenience: several of the worker's packages
drive a real tmux binary and carry no skip guard, so a stage that cannot install it fails the
build instead of going green having skipped exactly that coverage
([real-implementation-testing.md](../conventions/real-implementation-testing.md)).
`golang:1.26-bookworm` ships no tmux and runs the stage as root, so apt works; git needs nothing,
because that image derives from `buildpack-deps:bookworm-scm`. The install rides this stage alone —
the two other stages sharing the `golang` container scope their suites to `./internal/contracts/...`
and `-run TestCLIReference`, neither of which can reach a tmux test.

**The version is pinned, and the pin fails the build rather than drifting.** `3.3a-3` is bookworm's
own tmux — what the unpinned install already resolved to — so the pin changes which tmux runs not at
all, only whether a different one can arrive unannounced. That is worth a red build because the
worker's real-tmux helper carries timing guards added for exactly this tmux under this agent's load
([../../worker/docs/testing.md](../../worker/docs/testing.md)), and an unannounced bump would surface
as a flake rather than as a change. Debian's main archive holds one version per suite, so a point
release makes `tmux=3.3a-3` uninstallable and the stage fails at the install; the pin is then moved
by hand with those guards re-checked against the new tmux. There is deliberately no unpinned
fallback — it would restore exactly the drift the pin exists to stop. The `tmux -V` after it is not a
gate: it records in the build log which tmux the real-tmux suite ran against.

**The `golang` container declares its own share** — 2 CPU / 2Gi requested, 4 CPU / 4Gi limit — in
this repo's `Jenkinsfile` rather than inheriting from the `jenkins-agent kaniko` pod template, which
lives outside this repository. The CPU *limit* is the load-bearing half: `go test`'s default `-p`,
which bounds how many test binaries run at once, is the go command's own `GOMAXPROCS`, and a Go 1.26
command folds the container's cgroup CPU quota into that default. So the declared limit rather than
the agent node's core count is what decides how many of the worker's packages contend — and several
of them drive real tmux servers while they do.

The VCS stamping is disabled because the workspace is owned by a
different uid than the build user, so git refuses it as dubious ownership and the `cmd/worker` main
package would fail to build.

## CLI reference drift gate — the manual's `kc` pages are generated

`manual/docs/reference/cli/` is one page per cobra command, each the command's own `--help` output
captured verbatim. `go test ./cmd/worker -run TestCLIReference -update` regenerates it in place,
then `git add -A -- manual/docs/reference/cli` and `git diff --cached --exit-code` over that path.
**Staging before the diff is load-bearing here**: a plain `git diff` ignores untracked files, so a
new command's page the author forgot to commit would slip it. It runs after the Go stage — the same test
binary regenerates the pages, so a broken tree fails there first with a better message — and before
the image builds, because the `kubecoder-manual` image bakes these pages and a stale one must not
reach it.

## Two checks that ride inside image builds

- **`mkdocs build --strict`** runs in the `kubecoder-manual` image build and is the operator
  manual's *only* structural gate: a broken internal link, a nav entry pointing at a missing page,
  or a page missing from the nav fails there. There is no separate lint or pytest gate for the
  manual — its toolchain is the `manual` dependency group, deliberately outside
  `uv sync --all-packages` ([operator-manual.md](../conventions/operator-manual.md)).
- **`nginx -t`** runs in the `kubecoder-ingress` image build. It is a *syntax* check only and cannot
  see the load-bearing 660s `proxy_read_timeout` that keeps long `kc project` commands from 504ing;
  that one is only provable against a live instance
  ([controller-ingress.md](../platform/controller-ingress.md)).

## The architecture pipeline is separate

`Jenkinsfile.architecture` (the `AaC/*` jobs) validates the hand-authored
`docs/architecture/kubecoder.yaml` against the schema service and archives it for the federation to
collect. It builds and deploys nothing, and is deliberately separate so the model can be validated
without a deploy.
