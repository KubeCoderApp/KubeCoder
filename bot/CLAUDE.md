# KubeCoder — Bot

The Telegram menu adapter (**python-telegram-bot**, D062) that fronts the controller's REST API for
the operator. It holds no business logic and nothing durable: everything it does with the controller
is outbound on surface ① — the calls it makes, plus the fleet-wide state stream it subscribes to —
and it renders a click-first menu UI over the fleet it holds in memory. Nothing dials the bot; its
own inbound HTTP is its health probes. It never talks to the worker.

## Environment

- This app lives under `bot/` (uv project `kubecoder-bot`) in the `/work/KubeCoder` monorepo — one uv
  workspace, Python 3.13; shared wire models come from `packages/kubecoder-contracts`. The root
  `CLAUDE.md` and root `docs/` apply here.
- Work scoped to `bot/`, commit to the single shared repository.

## Specs + docs

Consumed contract: `../docs/api/controller-api.md` (①).
This subproject's design lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change that
alters a design or convention is not done until its doc (and, for a decision, the thin `DNNN` index)
reflects it.

## Invariants that break quietly if you miss them

- **Everything outbound to Telegram's messages goes through `messaging.py` — `send_or_edit`,
  `delete_message`, `send_alert`; everything to the controller goes through `ControllerClient`.** Do
  not add a second path of either.
- **`render.py` is pure** — data in, a `RenderedMessage` out. No I/O and no state, ever.
- **A token-less boot must still start.** `context.application` and `context.stream` are `None` then;
  guard for it.
- **`callback_data` is capped at 64 bytes** and an over-limit value raises at construction. Address an
  env sub-item through the stash in `stash.py`, keyed by the env token scoped to the message showing
  the screen, never by inlining the env id
  ([`docs/runtime/callback-data.md`](docs/runtime/callback-data.md)).
- **A UI chat holds one live message, and every view a handler renders is written through
  `handlers._show`** — a banner through the `_write` beneath it
  ([`docs/runtime/live-message.md`](docs/runtime/live-message.md)): that is what records the view
  the stream's repaint tests changes against, and what deletes the message it replaces. Register a new UI handler wrapped in `_holding_chat`, never a delegate it calls — the
  chat's lock is not reentrant, and the repaint takes it
  ([`docs/runtime/event-rendering.md`](docs/runtime/event-rendering.md)).
- **Never log a token-bearing URL** ([`docs/code-style.md`](docs/code-style.md)).

## Testing

Every feature ships with a test — a feature without one is incomplete. Tests live in `bot/tests/`; the
Telegram boundary runs **in-process** (a real `telegram.Update` through the real handler pipeline,
outbound payloads captured by a recording transport). Which suite a change belongs in:
[`docs/testing.md`](docs/testing.md); the fixtures and the two mid-round-trip hooks:
[`docs/test-harness.md`](docs/test-harness.md).

Two **cross-app suites** reach into the controller. `tests/test_controller_app_crossapp.py` drives
the **real controller ASGI app** in-process via `kubecoder_controller.testing.build_controller_app`,
behind the bot's own `ControllerClient` over `httpx.ASGITransport`, to pin every surface-① route and
verb — and, where a handler picks between two success codes, which one it picks — against the actual
handler. `tests/test_issue_detail_budgets_crossapp.py` imports the controller's `EnvIssue` producers
and measures the prose each one writes against the real render budgets that clamp it. That is why
`kubecoder-controller` is a **dev-group** dependency in `bot/pyproject.toml` — it is never a runtime
one; the bot only ever reaches the controller over HTTP.

## Verification commands

```bash
uv run ruff check .   # must be clean before committing
uv run ruff format --check .   # layout — `ruff format .` fixes
uv run --all-packages pytest bot     # this app's tests
uv run --all-packages pytest         # the full workspace suite
```
