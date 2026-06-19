# KubeCoder — Worker

The worker is an in-pod agent — one instance per environment pod — that exposes a small
per-env-token REST surface (surface ③) to the controller and sets the environment up: it
wires GitHub auth, runs the manifest's setup hooks, renders `~/.claude/CLAUDE.md`,
launches/resumes Claude in tmux, and runs the VS Code code-tunnel on request. It is a
consumer of the controller, never the leader — there is **no** worker→controller surface;
all env config arrives declaratively via a mounted `env.json` plus pod env vars.

It is a **native static Go binary** (`CGO_ENABLED=0`), shipped as a single-binary image and
copied into the env pod's shared volume at `/opt/kubecoder-worker/worker`. The stdlib covers
every surface (`net/http`, `encoding/json`, `text/template`, `crypto/subtle`, `os/exec`,
`log/slog`); do not add a third-party dependency without a real justification.

## Sandbox environment

- The monorepo is available at `/work/KubeCoder`. The `controller` and `bot` apps plus the
  shared `kubecoder-contracts` package are a Python uv workspace; **the worker is a standalone
  Go module** under `worker/` (module `github.com/pvginkel/KubeCoder/worker`, go 1.24).
- This app lives under `worker/`. Dev agents work scoped to the `worker/` subdirectory but
  commit to the single shared repository.
- Wire types come from the generated `worker/internal/contracts/` package (a slice-001
  projection of `kubecoder-contracts`). **Never hand-edit anything under
  `internal/contracts/`** — it is regenerated and drift-gated in CI.

## Design philosophy

- **Always do the clean refactor.** When changing an interface, a data model, or a contract:
  update every caller, fix every test, change every reference. Do not leave the old version
  alive alongside the new one "for now." Do not add optional parameters that default to old
  behavior. Do not create adapter layers, shims, thunks, or trampolines that translate
  between old and new. The number of files changed is not a cost; incomplete migrations are.
- **No backwards compatibility.** This project has no external consumers. All subprojects are
  developed and deployed together. There is never a reason to preserve an old interface for
  compatibility.
- **No tombstones.** When code is replaced or removed, delete it completely. No commented-out
  code, no `// removed` markers, no stub functions, no re-exports at old import paths, no
  "see X instead" doc comments.

## Specs repo

Planning documents (change briefs, plans, plan reviews, code reviews) are stored in a
separate specs repo at `../KubeCoderSpecs`. If you need context on a slice, feature, or prior
design decision, look there — the worker's requirements live in `slices/archive/worker.md`, its REST
+ input contract in `api/worker-api.md`, and the DNNN rationale in `decisions.md`.

## Documentation

Project-specific documentation is organized by topic area in **`docs/`**. See
**`docs/index.md`** for the full index — it links to topic areas like code style, testing,
and worker-specific conventions. `docs/index.md` is the entry point; plan-writers survey it
to build the required reading list for each plan.

This `CLAUDE.md` intentionally stays lean. It is prepended to every turn and to every
dev-agent subagent dispatched from this subproject, so every line here is paid for many
times over.

## Testing expectations

- Every feature must ship with test coverage. A feature without a test is incomplete.
- Tests live beside the code as `*_test.go` (one per source file/area). Surface-③ tests drive
  the built handler through `net/http/httptest`; subprocess/tmux/git/tunnel/filesystem I/O is
  faked via injectable seams and `t.TempDir()`, never a real binary or the network. The setup
  state machine runs under `-race`.
- See `docs/testing.md` for fixtures, patterns, and infrastructure.

## Code quality

Before committing, run all of these from `worker/` and ensure they are clean:

```bash
gofmt -l .        # must print nothing
go vet ./...
go build ./...
go test ./...
```

If any step fails, fix it before handing work back.

## Decision-making

When deciding how to approach a problem, choose an approach and commit to it. Avoid
revisiting decisions unless you encounter new information that directly contradicts your
reasoning. If you're weighing two approaches, pick one and see it through. You can always
course-correct later if the chosen approach fails.

Do not over-explore the codebase. Read what you need for the task at hand. If you've found
the relevant files and understand the patterns, start working — don't keep searching for
more context.
