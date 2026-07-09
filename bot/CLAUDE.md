# KubeCoder — Bot

This is the bot of KubeCoder — a Telegram menu adapter (built on **python-telegram-bot /
PTB**, D062) that fronts the controller's REST API for the operator. It holds no business
logic: it reconciles env state *from the controller* (surface ①), renders a click-first
menu/callback UI, and consumes lifecycle push events on its `/callbacks` sink (surface ②).
It never talks to the worker.

## Environment

- This app lives under `bot/` (uv project `kubecoder-bot`) in the `/work/KubeCoder` monorepo —
  one uv workspace (Python 3.13); shared wire models come from `packages/kubecoder-contracts`.
  The root `CLAUDE.md` and root `docs/` apply here.
- Work scoped to `bot/`, commit to the single shared repository.

## Specs + docs

Slice artifacts and prior design live in `../KubeCoderSpecs` (requirements + acceptance:
`slices/archive/bot.md`; consumed contracts: `api/controller-api.md` ① and
`api/controller-events.md` ②). This subproject's design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until
its doc (and, for a decision, the thin `DNNN` index) reflects it.

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live in
`bot/tests/`; the Telegram boundary runs **in-process** (a real `telegram.Update` through the real
handler pipeline, outbound payloads captured by a recording transport). Fixtures, patterns, and
the settled faking policy: [`docs/testing.md`](docs/testing.md).

## Verification commands

```bash
uv run ruff check .   # lint/format pipeline — must be clean before committing
uv run pytest bot     # this app's tests
uv run pytest         # the full workspace suite
```
