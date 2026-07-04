# KubeCoder — Worker

The worker is an in-pod agent — one instance per environment pod — that exposes a small
per-env-token REST surface (surface ③) to the controller and sets the environment up: it
wires GitHub auth, runs the manifest's setup hooks, renders `~/.claude/CLAUDE.md`,
launches/resumes Claude in tmux, and runs the VS Code code-tunnel on request. It is a
consumer of the controller, never the leader — there is **no** worker→controller surface;
all env config arrives declaratively via a mounted `env.json` plus pod env vars.

It is a **native static Go binary** (`CGO_ENABLED=0`), shipped in a self-contained `scratch`
image mounted into the env pod as a read-only ImageVolume at `/opt/kubecoder`; the controller
launches `/opt/kubecoder/bin/worker` (D121).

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
+ input contract in `api/worker-api.md`, and the `DNNN` decisions the code cites are indexed in
`decisions.md`, with their rationale in the project `docs/` (see Documentation).

## Documentation

This subproject's design + conventions live in **`docs/`** as small, single-topic docs indexed
by **`docs/index.md`** — the entry point a plan's required-reading list is built from, so keep
each doc small and its index line precise. Cross-cutting and system-level design lives in the
**root** [`docs/`](../docs/index.md), and the [documentation model](../docs/documentation-model.md)
is how the whole set is organized and kept current. A change that alters the design or a convention
here is not done until its doc — and, for a decision, the thin `DNNN` index — reflects it.

This `CLAUDE.md` intentionally stays lean. It is prepended to every turn and to every
dev-agent subagent dispatched from this subproject, so every line here is paid for many
times over.

## Testing expectations

- Every feature must ship with test coverage. A feature without a test is incomplete.
- Tests live beside the code as `*_test.go` (one per source file/area). Surface-③ tests drive
  the built handler through `net/http/httptest`. **Current suite state:** subprocess/tmux/git/
  tunnel/filesystem I/O is faked via injectable seams and `t.TempDir()`. The setup state machine
  runs under `-race`.
- **Policy — fake only what we don't control**
  (root [`docs/conventions/real-implementation-testing.md`](../docs/conventions/real-implementation-testing.md)):
  tmux and git are controlled binaries and belong under real test coverage (throwaway `tmux -L`
  servers, scratch repos in `t.TempDir()`); the seam-faked suite is a legacy exception with
  migration tracked on the Triage board (CI's golang stage gains tmux in the same slice). Until it
  lands: any change that composes or parses a real tool's CLI must probe the real binary ad hoc in
  the sandbox (e.g. `tmux -L probe …`) and shape fakes from captured output — imagined fixtures are
  how four tmux-class defects escaped to prod. Truly external effects (the MS tunnel relay, the
  network) stay faked.
- See `docs/testing.md` for fixtures, patterns, and infrastructure.

## Packaging the VS Code session-restore extension (slice 034 / D121)

The worker ships the packaged VS Code session-restore extension as a plain image file at
`share/extension.vsix` (NOT Go-embedded) and installs it into the per-pod VS Code server via
`code tunnel --install-extension`. At runtime the worker locates it relative to its own executable
— the binary is at `bin/worker`, so the vsix is the sibling `../share/extension.vsix` — and gates
the install flag on that file existing (present → install; absent → omit). The `.vsix` is a
**build-time artifact**, produced by `scripts/package-extension.sh` and staged at the gitignored
`build/extension.vsix`, which the scratch `Dockerfile` `COPY`s into the image at
`share/extension.vsix`. **This script is the single source CI invokes**, and it **must run before
the image build** (a build with no prior packaging run hard-fails at the `COPY`). A dev `go build`
/ `go test` needs no vsix — the resolver simply reports it absent and the tunnel omits the flag (a
loud `slog.Warn`).

```bash
# From worker/ (the script resolves paths from its own location, so any cwd works):
scripts/package-extension.sh                  # no arg → packages the committed 0.0.1
scripts/package-extension.sh 0.0.${BUILD_NUMBER}   # CI → packages at the build-numbered version
```

No arg packages the committed `0.0.1` and leaves `package.json` clean; CI passes
`0.0.${BUILD_NUMBER}` (the version-only `--no-update-package-json` / `--no-git-tag-version` flags
are applied only on that branch). The staged `build/extension.vsix` is gitignored and must never be
committed.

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
