# KubeCoder — Worker

The worker is an in-pod FastAPI agent — one instance per environment pod — that exposes a
small per-env-token REST surface (surface ③) to the controller and sets the environment up:
it wires GitHub auth, runs the manifest's setup hooks, renders `~/.claude/CLAUDE.md`,
launches/resumes Claude in tmux, and runs the VS Code code-tunnel on request. It is a
consumer of the controller, never the leader — there is **no** worker→controller surface;
all env config arrives declaratively via a mounted `env.json` plus pod env vars.

## Sandbox environment

- The monorepo is available at `/work/KubeCoder` (one uv workspace, Python 3.13: the
  `controller`, `worker`, `bot` apps plus the shared `kubecoder-contracts` package).
- This app lives under `worker/`. Dev agents work scoped to the `worker/` subdirectory but
  commit to the single shared repository.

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
  code, no `# removed` markers, no stub functions, no re-exports at old import paths, no
  "see X instead" docstrings.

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
- Tests live in `worker/tests/` (flat, one `test_<module>.py` per source module). Shared
  fixtures (`make_settings`, `make_context`) are in `tests/conftest.py`; API tests drive the
  app through FastAPI's `TestClient`; subprocess/tmux/git/tunnel I/O is faked via
  `monkeypatch` and `tmp_path`, never a real binary or network.
- See `docs/testing.md` for fixtures, patterns, and infrastructure.

## Code quality

Before committing, verify:

```bash
uv run ruff check .
```

If any step fails, fix it before handing work back.

Individual tools (when you want to run a subset):

```bash
uv run pytest worker    # this app's tests only
uv run pytest           # the full workspace suite
```

## Decision-making

When deciding how to approach a problem, choose an approach and commit to it. Avoid
revisiting decisions unless you encounter new information that directly contradicts your
reasoning. If you're weighing two approaches, pick one and see it through. You can always
course-correct later if the chosen approach fails.

Do not over-explore the codebase. Read what you need for the task at hand. If you've found
the relevant files and understand the patterns, start working — don't keep searching for
more context.
