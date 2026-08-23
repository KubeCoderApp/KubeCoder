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

## Contracts drift gate — the Go projection must be committed

`packages/kubecoder-contracts` is the Python source of truth; the worker's Go contracts
(`worker/internal/contracts/contracts.schema.json`, the golden fixtures, and `contracts_gen.go`) are
a derived projection of it (D067, [go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)).
The gate re-emits that projection and fails on any diff:

```
uv run --no-sync python -m tools.contracts_codegen
go install github.com/atombender/go-jsonschema@v0.22.0
go-jsonschema --only-models --tags json -p contracts -o internal/contracts/contracts_gen.go internal/contracts/contracts.schema.json
test -z "$(gofmt -l internal/contracts)"
go vet ./internal/contracts/... && go test ./internal/contracts/...
git add -A -- worker/internal/contracts && git diff --cached --exit-code -- worker/internal/contracts
```

**Staging before the diff is deliberate**: a plain `git diff` ignores untracked files, so a
contracts change that adds a new model — and therefore a new golden fixture the author forgot to
commit — would slip a bare diff.

**Only the Go codegen closure trips this gate, not every contract change.** The projection is
scoped to `ROOT_MODELS` in `tools/contracts_codegen/__main__.py` — the worker REST / input / SSE
root models — plus `ProblemType`, merged in separately because `Problem.type` is typed `str` and so
is unreachable transitively. Adding a `ProblemType` slug or touching a worker-projected shared model
requires a regen; the controller↔bot event and REST types (`EventType`, `EventEnvelope`,
`Environment`, `EnvStatus`, `PortType`) are not in `ROOT_MODELS` and produce zero Go diff.

**The root pytest suite mirrors the front half of this gate**, so drift that reaches an emitted
artifact or a projection field name reds where the model was edited rather than on the push. What
stays CI's alone is the pinned generator itself and the `gofmt` / `go vet` / `go test` passes over
the package — everything the mirror cannot run
([go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md)). Drift that never reaches a
field name — a changed type, an `omitempty` tag, an enum value — passes the mirror and bounces here
instead. **After any worker-shared contracts change, regenerate and commit the Go contracts before
pushing**: reproduce the six commands above locally first.

## Package the VS Code extension

`worker/scripts/package-extension.sh 0.0.${BUILD_NUMBER}` followed by
`test -s worker/build/extension.vsix`. It runs **before** the `kubecoder-vsix` image build, because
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
then the same stage-and-diff shape as the contracts gate. It runs after the Go stage — the same test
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
