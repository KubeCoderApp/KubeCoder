# KubeCoder — Bot

This is the bot of KubeCoder — a Telegram menu adapter (built on **python-telegram-bot /
PTB**, D062) that fronts the controller's REST API for the operator. It holds no business
logic: it reconciles env state *from the controller* (surface ①), renders a click-first
menu/callback UI, and consumes lifecycle push events on its `/callbacks` sink (surface ②).
It never talks to the worker.

## Sandbox environment

- The monorepo is available at `/work/KubeCoder` — a single uv workspace (Python 3.13).
  This app lives under `bot/` (its own uv project, `kubecoder-bot`); shared wire-contract
  models come from `packages/kubecoder-contracts` as a workspace dependency.
- Dev agents work scoped to the `bot/` subdirectory but commit to the single shared
  repository (straight to `main` — small, focused commits).

## Design philosophy

- **Always do the clean refactor.** When changing an interface, a data model, or a contract: update every caller, fix every test, change every reference. Do not leave the old version alive alongside the new one "for now." Do not add optional parameters that default to old behavior. Do not create adapter layers, shims, thunks, or trampolines that translate between old and new. The number of files changed is not a cost; incomplete migrations are.
- **No backwards compatibility.** This project has no external consumers. All subprojects are developed and deployed together. There is never a reason to preserve an old interface for compatibility.
- **No tombstones.** When code is replaced or removed, delete it completely. No commented-out code, no `# removed` markers, no stub functions, no re-exports at old import paths, no "see X instead" docstrings.

## Specs repo

Planning documents (change briefs, plans, plan reviews, code reviews) are stored in a separate specs repo at `../KubeCoderSpecs`. If you need context on a slice, feature, or prior design decision, look there. The bot's requirements + acceptance live in `../KubeCoderSpecs/slices/archive/bot.md`; the API it consumes is `../KubeCoderSpecs/api/controller-api.md` (surface ①) and `../KubeCoderSpecs/api/controller-events.md` (surface ②); the PTB substrate is decision D062.

## Documentation

This subproject's design + conventions live in **`docs/`** as small, single-topic docs indexed by **`docs/index.md`** — the entry point a plan's required-reading list is built from, so keep each doc small and its index line precise. Cross-cutting and system-level design lives in the **root** [`docs/`](../docs/index.md), and the [documentation model](../docs/documentation-model.md) is how the whole set is organized and kept current. A change that alters the design or a convention here is not done until its doc — and, for a decision, the thin `DNNN` index — reflects it.

This `CLAUDE.md` intentionally stays lean. It is prepended to every turn and to every dev-agent subagent dispatched from this subproject, so every line here is paid for many times over.

## Testing expectations

- Every feature must ship with test coverage. **A feature without a test is incomplete.**
- Tests live in `bot/tests/`. The Telegram boundary is exercised **in-process** (PTB's
  recommended style): a real `telegram.Update` is driven through the real handler pipeline
  (`Application.process_update`) and assertions are made on the outbound Bot API payloads
  captured by a recording transport. Only the network is stubbed; routing, the auth gate,
  and conversation state all run for real.
- The controller (surface ①) is a hand-rolled `FakeController` in `conftest.py`; its request
  shaping is contract-tested separately against `httpx.MockTransport` in
  `test_controller_client.py`.
- **Policy note** (root
  [`docs/conventions/real-implementation-testing.md`](../docs/conventions/real-implementation-testing.md)):
  fake only what we don't control. The recorded Telegram transport is correct — Telegram is
  external. `FakeController` fakes our own controller — a legacy exception with migration (real
  in-process controller app) tracked on the Triage board. Maintaining it for new endpoints is fine
  while the exception stands; introducing NEW fakes of other controlled components is not.
- See `docs/testing.md` for fixtures, patterns, and infrastructure.

## Code quality

Before committing, verify:

```bash
uv run ruff check .
```

This runs the full lint/format pipeline. If any step fails, fix it before handing work back.

Individual tools (when you want to run a subset):

```bash
uv run pytest bot     # this app's tests only
uv run pytest         # the full workspace suite
```

## Decision-making

When deciding how to approach a problem, choose an approach and commit to it. Avoid revisiting decisions unless you encounter new information that directly contradicts your reasoning. If you're weighing two approaches, pick one and see it through. You can always course-correct later if the chosen approach fails.

Do not over-explore the codebase. Read what you need for the task at hand. If you've found the relevant files and understand the patterns, start working — don't keep searching for more context.
