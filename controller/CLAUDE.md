# KubeCoder — Controller

The controller is the FastAPI **control plane** of KubeCoder — "the brain." It owns the
inbound REST API (surface ①) and the outbound lifecycle-event contract (surface ②), and it
reconciles per-project dev environments as Kubernetes objects labelled `env-id` (no
database). It is the **leading subproject**: the bot and the worker consume its API and
events, so contract changes here ripple outward.

## Sandbox environment

- The monorepo is at `/work/KubeCoder` — one uv workspace (Python 3.13), with this app under
  `controller/` (its own uv project; shared wire models in `packages/kubecoder-contracts`).
- Dev agents work scoped to the `controller/` subdirectory but commit to the single shared
  repository.

## Design philosophy

- **Always do the clean refactor.** When changing an interface, a data model, or a contract:
  update every caller, fix every test, change every reference. Do not leave the old version
  alive alongside the new "for now." Do not add optional parameters that default to old
  behavior. Do not create adapter layers, shims, thunks, or trampolines that translate
  between old and new. The number of files changed is not a cost; incomplete migrations are.
- **No backwards compatibility.** This project has no external consumers. All subprojects are
  developed and deployed together. There is never a reason to preserve an old interface for
  compatibility.
- **No tombstones.** When code is replaced or removed, delete it completely. No commented-out
  code, no `# removed` markers, no stub functions, no re-exports at old import paths, no "see
  X instead" docstrings.

## Specs repo

Planning documents (change briefs, plans, plan reviews, code reviews) are stored in a
separate specs repo at `../KubeCoderSpecs`. The controller's requirements + acceptance live
in `slices/archive/controller.md`; the two wire contracts in `api/controller-api.md` (REST) and
`api/controller-events.md` (events); cross-cutting conventions in `api/README.md`. The `DNNN`
decisions the code cites are indexed in `decisions.md`, with their rationale in the project
`docs/` (see Documentation). If you need context on a slice, feature, or prior design decision,
look there.

## Documentation

This subproject's design + conventions live in **`docs/`** as small, single-topic docs indexed
by **`docs/index.md`** — the entry point a plan's required-reading list is built from, so keep
each doc small and its index line precise. Cross-cutting and system-level design lives in the
**root** [`docs/`](../docs/index.md), and the [documentation model](../docs/documentation-model.md)
is how the whole set is organized and kept current. A change that alters the design or a convention
here is not done until its doc — and, for a decision, the thin `DNNN` index — reflects it.

This `CLAUDE.md` intentionally stays lean. It is prepended to every turn and to every
dev-agent subagent dispatched from this subproject, so every line here is paid for many times
over.

## Testing expectations

- Every feature must ship with test coverage. A feature without a test is incomplete.
- Tests live in `controller/tests/`, one `test_<module>.py` per source module, and run with
  no cluster and no network: a `FakeCoreV1` stands in for the k8s API and the FastAPI
  `TestClient` drives the routes. `conftest.py` holds the shared config/settings/storage
  fixtures + fakes — reuse them.
- See `docs/testing.md` for the fixture conventions, the fake-k8s pattern, and the
  `InlineExecutor` that makes async bring-up/teardown deterministic.
- **Policy note** (root
  [`docs/conventions/real-implementation-testing.md`](../docs/conventions/real-implementation-testing.md)):
  fake only what we don't control. For k8s the **accepted approach (operator, 2026-07-04)** is:
  `FakeCoreV1` backs the unit suite, and behavior against the **real cluster is verified live** —
  the cluster is available to you via the sandbox kubeconfigs and live tests are expected, not
  optional, for changes whose k8s behavior a fake can't prove (scheduling, deletion timing,
  admission). This compromise is settled — don't stall or re-litigate it per slice (a structured
  real-k8s suite tier is parked as Triage #148). Maintaining `FakeCoreV1` for new reconcile surface
  is fine; introducing NEW fakes of other controlled components is not.

## Code quality

Before committing, verify:

```bash
uv run ruff check .
```

If it fails, fix it before handing work back.

Individual tools (when you want to run a subset):

```bash
uv run pytest controller   # this app's tests only
uv run pytest              # the full workspace suite (controller + worker + bot + contracts)
```

## Decision-making

When deciding how to approach a problem, choose an approach and commit to it. Avoid
revisiting decisions unless you encounter new information that directly contradicts your
reasoning. If you're weighing two approaches, pick one and see it through. You can always
course-correct later if the chosen approach fails.

Do not over-explore the codebase. Read what you need for the task at hand. If you've found
the relevant files and understand the patterns, start working — don't keep searching for more
context.
