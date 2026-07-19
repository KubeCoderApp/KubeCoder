# Testing

Grounded in `bot/tests/`. The bot was migrated to python-telegram-bot (D062) and the tests
moved with it: they are **in-process integration tests**, not unit tests of a mock surface.

## Where tests live

All tests are flat under `bot/tests/`:

- `conftest.py` — shared fixtures, fakes, the recording transport, the in-process driver,
  and canned contract objects. Read this first.
- `test_dispatcher.py` — the acceptance criteria (`slices/archive/bot.md` AC1–AC8) as end-to-end
  handler runs: menu UX, create-by-click, fuzzy create, blocked create, env actions, auth,
  tunnel, and surface-② event rendering.
- `test_callbacks.py` — the `POST /callbacks` sink (AC7) through FastAPI's `TestClient`:
  auth, de-dup, ack-fast, async render.
- `test_controller_client.py` — the surface-① client's request shaping + error mapping,
  contract-tested against `httpx.MockTransport`.
- `test_render.py` — the pure `render.py` functions (text + callback_data), no I/O.
- `test_state.py` — `BotState` message tracking + event de-dup/eviction.
- `test_config.py` — `load_settings` env parsing (chat-id CSV, secret passthrough, defaults).
- `test_health.py` — `/healthz` + `/readyz` (including the token-less offline boot).

`pytest` runs from the workspace root with `--import-mode=importlib` (root
`pyproject.toml`), so identically-named modules can coexist across apps with no
`__init__.py`. Run this app's tests with `uv run pytest bot`; the full suite with
`uv run pytest`.

## The in-process pattern (the core technique)

The Telegram boundary is exercised end-to-end with only the network stubbed:

- **`RecordingRequest`** (`conftest.py`) is a `telegram.request.BaseRequest` double. It
  records every outbound Bot API call as `(endpoint, payload)` — where `payload` is the
  decoded request parameters, so `reply_markup` is already a nested dict of
  `{text, callback_data}` — and answers with the minimal canned envelope PTB needs to parse
  a result (`_canned` handles `getMe`, `sendMessage`/`editMessageText`, else `True`). It is
  the **only** thing stubbed: routing, the auth gate, and `ConversationHandler` state all
  run for real.
- **`build_application(..., request=rec)`** (`context.py`) injects the recording transport;
  in production that slot holds PTB's HTTPX transport + `AIORateLimiter`. The test path skips
  the rate limiter and the real base URL.
- **`Driver`** (`conftest.py`) wraps an initialised `Application` and exposes
  `message(text, ...)`, `tap(callback_data, message_id=..., ...)`, and `event(envelope)`. It
  builds a real `telegram.Update` (`_message_update` / `_callback_update`) and feeds it
  through `app.process_update`. Bot-command messages get a real `BOT_COMMAND` entity so PTB's
  command filter fires.
- **`drive(controller, body, settings=...)`** runs an async `body(driver)` inside
  `asyncio.run` against a freshly built+initialised app (`bot_app` async context manager
  handles `initialize`/`shutdown`). Tests are written as a nested `async def body(d): ...`
  then `drive(controller, body)`.

Assertion helpers on `RecordingRequest`: `.sends` (all sendMessage+editMessageText, in
order), `.of(endpoint)`, `.answers`, `.last_text()`, `.last_callback_data()`,
`.last_button_text()`, `.endpoints`. Assert on what the operator would see (text +
buttons) and on which `message_id` was edited in place. Every endpoint is recorded by name, so a
non-message call is assertable the same way — `.of("sendChatAction")` is how the typing indicator
is pinned, with no harness change.

### Observing a flow *mid*-round-trip

Two hooks exist for the assertions source order cannot make. Both fire **before** the answer
returns, so they observe the world as it was *during* the call:

- **`RecordingRequest.on_request`** — an async `(endpoint, payload) -> None` awaited after a
  Telegram call is recorded and before its canned answer. It models the one thing the
  non-interleaved harness otherwise hides: another coroutine running while a Telegram round-trip is
  in flight, exactly as the `/callbacks` sink's `background.add_task` lets a surface-② event
  interleave with any handler `await`. `_interleave_event` (`test_dispatcher.py`) wraps it to
  deliver an event from inside a chosen request, which is how the D173 send → track → consume
  ordering is pinned.
- **`FakeController.on_call`** — a sync observer fired with the call tuple at the instant a
  controller call is made. Snapshotting the transport from inside it proves what had *already* gone
  to Telegram when the controller was called — the typed-input placeholder (D173) and the typing
  indicator both have to be up **before** the call, which final ordering alone cannot show. Every
  fake method records through `FakeController._record`, so a per-test override (e.g. one that adds
  an `await asyncio.sleep(...)` to fake a slow call) must call `self._record((...))` or it silently
  bypasses the observer.

A test that needs the typing indicator's *timing* shortens its two module constants
(`TYPING_START_DELAY_SECONDS`, `TYPING_INTERVAL_SECONDS`) with `monkeypatch.setattr` — the
`_fast_forward` helper in `test_dispatcher.py` — rather than sleeping for real seconds.

**One trap worth knowing when you slow something down deliberately:** `RecordingRequest.do_request`
awaits nothing unless `on_request` is set, so a default-harness flow runs to completion without ever
yielding to the event loop. Any assertion about a *background* task (does it get scheduled? does it
fire?) is therefore vacuous by default — the task simply never runs. Give the transport an
`on_request` that sleeps when the property under test depends on the loop actually turning; that is
what makes `test_a_fast_action_raises_no_typing_action_at_all` discriminate the indicator's start
delay rather than passing for free.

## The controller fake vs. the contract test

Two different boundaries, two different treatments — both deliberate (`conftest.py` docstring):

- **`FakeController`** stands in for the controller in handler tests. It is a hand-rolled
  fake with per-method canned results (`recents`, `matches`, `list_result`, `by_id`,
  `create_result`, `tunnel`, `capacity_view`, `delete_returns`), a `calls` log to assert
  *what was called with what*, and a `raise_on[method] = ControllerError(...)` hook to inject
  refusals. This is **not** a banned mock — surface ① is a boundary the project owns and
  specs; the fake just keeps the controller's k8s deps out of the bot tests.
- **The real `ControllerClient`** is contract-tested separately in
  `test_controller_client.py` against `httpx.MockTransport` — asserting method, URL, bearer
  header, request body, and that `problem+json` maps to `ControllerError` (and 404-on-delete
  → `None`). That's where request/response shaping is pinned.

## The sink tests

`test_callbacks.py` uses `make_sink_context` (`conftest.py`) to build a `BotContext` whose
Application records its Telegram calls, with `enable_polling=False` so the FastAPI lifespan
initialises the bot (events can render) but never starts long-polling. Driving through
`TestClient` runs the real auth/dedup/ack path; the post-response background render task
completes before the client returns, so the outbound Telegram payload is captured.

## Canned contract objects

`conftest.py` provides builders for the wire-contract models so tests stay readable:
`make_env`, `ready_env` (with port links), `event(type, env)`, `deleted_event`,
`admission_error`, `repo_item`, `scored`. Reuse and extend these rather than hand-building
pydantic models inline.

## What "covered" means

A feature is covered when it has a test at the right altitude:

- Operator-visible behaviour (a command, a tap, an event) → an in-process `Driver` test in
  `test_dispatcher.py` asserting the resulting Telegram payload.
- Pure rendering → a `test_render.py` test on the `RenderedMessage`.
- A new/changed controller call → a `test_controller_client.py` contract test against
  `MockTransport`.
- Auth, config, state, health changes → the matching focused module.

A feature without a test is incomplete (CLAUDE.md).

## Faking policy (settled)

Fake only what we don't control (root `docs/conventions/real-implementation-testing.md`). The
recorded Telegram transport is correct — Telegram is external. `FakeController` fakes our own
controller — a legacy exception with migration (real in-process controller app) tracked on the
Triage board; maintaining it for new endpoints is fine while the exception stands, but do not
introduce NEW fakes of other controlled components.
