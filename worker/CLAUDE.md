# KubeCoder — Worker

The worker is the in-pod agent — one per environment pod. One static Go binary that is eight
things, selected by its own argv[0] basename: the **env daemon** (`worker`) serving the controller's
surface ③, the **exec daemon** (`cexecd`) every tool sidecar runs as its container command, the
**build daemon** (`kanikod`) the image-builder sidecar runs as its own, the operator/agent **CLI**
(`kc`), the sibling-container exec client (`cexec`), the image-builder client (`kaniko`), the
write-scope box's **init** (`sandboxinit`) a sandboxed session's commands start through, and the
managed policy **render** (`renderpolicy`) an init container runs before the dev container starts.

## Environment

- **Standalone Go module** under `worker/` (`github.com/KubeCoderApp/KubeCoder/worker`, go 1.26) — it
  is **not** a uv workspace member, so `uv run pytest` never touches it. The root `CLAUDE.md` and root
  `docs/` still apply.
- Work scoped to `worker/`; commit to the single shared repository.
- **Never hand-edit anything under `internal/contracts/`** — it is generated from
  `packages/kubecoder-contracts` and drift-gated in CI.
- A **second `package main`** lives under `cmd/claude-shim`: the `claude` stand-in the suite runs in
  place of the real binary, and the binary the shim image ships. It imports nothing of the worker's
  own packages, and only `_test.go` files import it ([`docs/claude-shim/contract.md`](docs/claude-shim/contract.md)).

## Invariants to respect

- **No daemon originates a call.** Nothing in the serve path imports
  `internal/controllerclient`, and neither socket daemon dials anything at all — each only answers
  its socket.
  The **CLI** modes are a different matter — `kc env restart`, `env stop`, `env rename`,
  `env check`, `env describe`, `catalog`, `status` and the three `timer` verbs dial surface ① for
  their own env as short-lived client processes. Keep that split: a new *server*-path controller
  call is a design change.
- **The module imports no `k8s.io/*` package.** `cexec` runs over the in-pod exec socket, not the
  Kubernetes API server; reintroducing a client-go dependency is a design change.
- **slog belongs to the daemons.** Every `kc` arm runs under a dead handler, so a CLI path with
  something to say must print it through its injected writer.
- **Every non-2xx the worker *renders* is problem+json** via `internal/problem` — never `http.Error`.
- **Surface-③ routes carry the bearer wrap per route**, not as mux middleware: a new route is
  unauthenticated until you wrap it.
- Two generated artifacts must be regenerated and committed with the change that moves them: the Go
  contracts projection and the `kc` CLI reference under `manual/docs/reference/cli/`.
- **Fail-safe over CLI internals.** A fix around Claude Code's CLI or stream-json behaviour takes the
  blunt robust option — over-wait, never drop data — over one keyed on an undocumented flag, a field
  read out of the bundle, or a status text whose meaning varies by code path; a small delay is an
  accepted cost. Present the precise option as the alternative, not the default. The one sanctioned
  exception is the `origin` mark on a message written into a running headless turn, which the
  feature cannot work without
  ([`docs/sessions/headless-engine.md`](docs/sessions/headless-engine.md#an-opted-in-message-joins-the-turn-in-flight-d306)).

## Specs + docs

Wire contracts live in `../docs/api/`. This subproject's design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until its
doc (and, for a decision, the thin `DNNN` index) reflects it.

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live beside the code as
`*_test.go`; surface-③ tests drive the built handler through `net/http/httptest`; fakes and the shared
factory live in `internal/internaltest`; the whole module runs under `-race`, in CI and locally alike.
The `claude` both the launcher and the headless engine spawn is the shim, built by the suite itself,
save in the one test that needs a turn held open
([`docs/claude-shim/in-the-suite.md`](docs/claude-shim/in-the-suite.md)).
Patterns and the real-implementation policy: [`docs/testing.md`](docs/testing.md).

## Verification commands

The gate is the three `kc project` verbs, the statements the pipeline runs; ensure all three are
clean before committing:

```bash
kc project lint --project worker    # gofmt -l . (must print nothing) + go vet ./...
kc project build --project worker   # go build ./...
kc project test --project worker    # go test -race ./... + the contracts drift gate
```

`python3 tools/run_tests.py`, run from `worker/`, runs the four Go commands directly, for a shell
with Go on PATH, and prints `GATE GREEN` / `GATE RED`. There is no `golangci-lint` and no
`go generate` in this module.
