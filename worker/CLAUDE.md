# KubeCoder — Worker

The worker is the in-pod agent — one per environment pod. One static Go binary that is six things,
selected by its own argv[0] basename: the **env daemon** (`worker`) serving the controller's surface
③, the **exec daemon** (`cexecd`) every tool sidecar runs as its container command, the **build
daemon** (`kanikod`) the image-builder sidecar runs as its own, the operator/agent **CLI** (`kc`),
the sibling-container exec client (`cexec`), and the image-builder client (`kaniko`).

## Environment

- **Standalone Go module** under `worker/` (`github.com/pvginkel/KubeCoder/worker`, go 1.26) — it is
  **not** a uv workspace member, so `uv run pytest` never touches it. The root `CLAUDE.md` and root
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
  `env describe`, `catalog`, `status` and the three `timer` verbs dial surface ① for their own env
  as short-lived client processes. Keep that split: a
  new *server*-path controller call is a design change.
- **The module imports no `k8s.io/*` package.** `cexec` runs over the in-pod exec socket, not the
  Kubernetes API server; reintroducing a client-go dependency is a design change.
- **slog belongs to the daemons.** Every `kc` arm runs under a dead handler, so a CLI path with
  something to say must print it through its injected writer.
- **Every non-2xx the worker *renders* is problem+json** via `internal/problem` — never `http.Error`.
- **Surface-③ routes carry the bearer wrap per route**, not as mux middleware: a new route is
  unauthenticated until you wrap it.
- Two generated artifacts must be regenerated and committed with the change that moves them: the Go
  contracts projection and the `kc` CLI reference under `manual/docs/reference/cli/`.

## Specs + docs

Wire contracts live in `../docs/api/`. This subproject's design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until its
doc (and, for a decision, the thin `DNNN` index) reflects it.

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live beside the code as
`*_test.go`; surface-③ tests drive the built handler through `net/http/httptest`; fakes and the shared
factory live in `internal/internaltest`; the whole module runs under `-race`, in CI and locally alike.
The `claude` both the launcher and the headless engine spawn is the shim, built by the suite itself
([`docs/claude-shim/in-the-suite.md`](docs/claude-shim/in-the-suite.md)).
Patterns and the real-implementation policy: [`docs/testing.md`](docs/testing.md).

## Verification commands

Run from `worker/` and ensure all four are clean before committing:

```bash
gofmt -l .        # must print nothing — it exits 0 even when files need formatting
go vet ./...
go build ./...
go test -race ./...
```

`python3 tools/run_tests.py` runs exactly these four and prints `GATE GREEN` / `GATE RED`. The
pipeline splits them across three verbs — `kc project lint --project worker` is gofmt + `go vet`,
`build` is `go build`, and `test` is `go test -race` plus the contracts drift gate — so the `test`
verb alone is not the four above. There is no `golangci-lint` and no `go generate` in this module.
