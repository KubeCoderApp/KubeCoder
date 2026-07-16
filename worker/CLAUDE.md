# KubeCoder — Worker

The worker is an in-pod agent — one instance per environment pod — that exposes a small
per-env-token REST surface (surface ③) to the controller and sets the environment up: it
wires GitHub auth, runs the manifest's setup hooks, renders the per-env Claude preamble to
`/etc/claude-code/CLAUDE.md` (D137), launches/resumes Claude in tmux, and runs the VS Code
code-tunnel on request. It is a
consumer of the controller, never the leader — there is **no** worker→controller surface;
all env config arrives declaratively via a mounted `env.json` plus pod env vars.

It is a **native static Go binary** (`CGO_ENABLED=0`), shipped in a self-contained `scratch`
image mounted into the env pod as a read-only ImageVolume at `/opt/kubecoder` (D121).

## Environment

- **The worker is a standalone Go module** under `worker/`
  (`github.com/pvginkel/KubeCoder/worker`, go 1.24) in the `/work/KubeCoder` monorepo (the
  Python apps are a uv workspace). The root `CLAUDE.md` and root `docs/` apply here.
- Work scoped to `worker/`, commit to the single shared repository.
- Wire types come from the generated `worker/internal/contracts/` package. **Never hand-edit
  anything under `internal/contracts/`** — it is regenerated and drift-gated in CI.

## Specs + docs

Slice artifacts and prior design live in `../KubeCoderSpecs` (requirements:
`slices/archive/worker.md`; REST + input contract: `api/worker-api.md`). This subproject's design
lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change that alters a design or
convention is not done until its doc (and, for a decision, the thin `DNNN` index) reflects it.
The VS Code extension packaging/install model is
[`docs/vscode-extension.md`](docs/vscode-extension.md).

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live beside the
code as `*_test.go`; surface-③ tests drive the built handler through `net/http/httptest`; the
setup state machine runs under `-race`. Patterns, seams, and the settled tmux/git
real-coverage policy: [`docs/testing.md`](docs/testing.md).

## Verification commands

Run all of these from `worker/` and ensure they are clean before committing:

```bash
gofmt -l .        # must print nothing
go vet ./...
go build ./...
go test ./...
```
