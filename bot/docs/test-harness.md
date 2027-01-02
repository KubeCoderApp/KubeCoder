# The test harness

Everything in `bot/tests/conftest.py`. Read this before writing a bot test — most of what a test needs
already exists here, and the two mid-flight hooks at the end are the only way to assert some of the
orderings this bot depends on.

## Driving Telegram in process

- **`RecordingRequest`** is a `telegram.request.BaseRequest` double and the **only** thing stubbed.
  It records every outbound Bot API call as `(endpoint, payload)` — `payload` is the *decoded*
  request parameters, so a `reply_markup` is already a nested dict of `{text, callback_data}` — and
  answers with the minimal canned envelope PTB needs to parse a result (`getMe`, `sendMessage`,
  `editMessageText`, else `True`). A `sendMessage` answers with the next sequential message id from
  `SENT_MESSAGE_ID`; an edit echoes the id it targeted. It can be constructed to raise on named
  endpoints, or to raise a PTB `BadRequest` under a predicate, which is how the degrade paths are
  exercised.
- **It models what each chat holds**, the way Telegram applies a call: `held(chat_id)` is every bot
  message the chat holds, by id, as last written (`HeldMessage`: the payload, and whether it was sent
  carrying a reply keyboard). An edit of a message sent with a reply keyboard is refused with
  `Message can't be edited`, an edit or a delete of a deleted message with `… not found`, and a
  message the bot never sent here — one a test taps, standing for a message from before the test —
  is taken to exist when it is first edited or deleted. Assert on `held` for what the operator is
  left looking at: a refused edit is still a recorded call.
- **`build_application(..., request=rec)`** injects it. In production that slot holds PTB's HTTPX
  transport plus `AIORateLimiter`; the test path skips both, and *everything else* — routing, the auth
  gate, `ConversationHandler` state — runs for real.
- **`Driver`** wraps an initialised `Application` together with its transport, `FakeController`,
  `BotState`, `Settings`, `EventRenderer`, `SessionSets`, `TimerSet` and `FakeClock`.
  `message(text, …)` and `tap(callback_data, …)` build a real `telegram.Update` (a genuine
  `BOT_COMMAND` entity is attached when the text starts with `/`, so PTB's command filter fires) and
  feed it through `app.process_update`. Both take a `chat_type` and a `user_id` — the chat's own id
  unless given, as in a private chat; a group needs the member named. `tap(…, on=payload)` hands the
  tap the recorded send or edit of the message its button sits on, so the callback carries that
  message's text, entities and keyboard as Telegram delivers them — what a banner on an alert, or on
  a message that is not live, is rebuilt from. `live(chat_id)` is the chat's live message and its
  view. Three more build the message shapes that are *not* the operator typing an answer — a
  distinction the merged create/rename conversation acts on ([ux/navigation.md](ux/navigation.md)):
  `photo()`, a message carrying no text at all and standing for the whole
  sticker/voice/document/location class, plus `edited(text)` and `forwarded(text)`.
  `state_frame(env)`, `gone_frame(env_id)`, `sessions_frame(env_id, sessions)`, `notification_frame(env_id, message)`,
  `timer_frame(timer)` and `timer_gone_frame(timer_id)` call six of the renderer's entry points
  directly — it is not a PTB handler, so it is driven on its own. The seventh, `handle_enrollment`,
  has no `Driver` shorthand: a test builds the payload with `make_enrollment` and calls the renderer
  or the subscriber with it.
- **Every frame helper settles**: it returns once the repaints the frame scheduled have landed
  (`settle()`). The repaints are paced by the `FakeClock` the renderer is built with
  (`make_renderer`): a sleep advances the clock at once and is recorded, and a test that sets its
  `gate` holds every sleep until it sets the event, so a deferred repaint stays deferred while the
  test acts. A test of the coalescing calls the renderer's `handle_*` itself, back to back, and then
  `settle()`. A frame delivered from inside a handler's Telegram call must not settle — the repaint
  waits for the chat lock that handler holds, and the test deadlocks.
- **`Driver.seed(*envs, unprojectable=[…])`** establishes the baseline the rest of the test is
  observed against, through the production entry point (`EventRenderer.seed`). It makes the same envs
  the `FakeController`'s answer to `list_environments`, so a handler rendering the list afterwards
  sees the fleet the bot adopted; `unprojectable` fills the same answer's second class, which is how
  a degraded fetch is driven from the production entry point. Seeding is silent, so a test that wants
  an *alert* seeds the before-state and then delivers a frame carrying the after-state. Silent is not
  inert, though: the seed marks every env it adopted, so a chat with a live message sees it repainted
  ([runtime/event-rendering.md](runtime/event-rendering.md)), while a test that seeds before any
  chat has one sees nothing at all.
- **`make_settings(**overrides)`** is the `Settings` a harness app runs on unless a test passes its
  own: `CHAT_ID` the one UI chat, and the alerts in `ALERT_CHAT_ID`, a group id in no UI list, so a
  test proves an alert lands there and nowhere else. A test wanting one chat in both roles passes
  `alert_chat_ids=frozenset({CHAT_ID})`.
- **`bot_app(controller, …)`** is the async context manager that builds and initialises all of that;
  **`drive(controller, body, …)`** is the synchronous entry point that runs an `async def body(d)`
  inside `asyncio.run` against a fresh app. Almost every dispatcher test is a nested `async def body`
  plus a `drive(...)` call.
- **`make_app_context(...)`** builds a `BotContext` for the lifespan and health tests, with
  `enable_polling=False` so the lifespan initialises the bot (frames can render) but never starts
  long-polling. It wires a real `FleetSubscriber` over a **`FakeStream`**: one positional entry per
  connect attempt — the SSE text lines that connect hands over, or an exception to raise instead —
  with the last entry repeating, so a one-entry stream always behaves the same way. `park=True` holds
  a connect open the way a real stream does; without it the lines end in EOF, which is how a reconnect
  is driven. Its `dialed` / `drained` `threading.Event`s are what a `TestClient` body — running on
  another thread — waits on, `drained` being past the seed and past the last frame's render.

Assertion helpers on the transport: `.held(chat_id)` (above), `.sends` (every `sendMessage` +
`editMessageText`, in order),
`.of(endpoint)`, `.answers`, `.endpoints`, `.last_text()`, `.last_callback_data()`,
`.last_button_text()`, `.buttons_of()`, and the reply-keyboard accessors. Assert on what the operator
would see — text and buttons — and on which `message_id` was edited in place. **Every** endpoint is
recorded by name, so a non-message call is assertable the same way: `.of("sendChatAction")` is how the
typing indicator is pinned, with no harness change.

## `FakeController`

Per-method canned attributes (`recents`, `matches`, `list_result`, `unprojectable`, `by_id`,
`create_result`, `tunnel`, `cwds`, `session_op`, `capacity_view`, `delete_returns`,
`cleanup_returns`, `rename_returns`, `clients`, and `base_url`, KubeCoder's own address, `None` by
default), a `calls` log, and
`raise_on[method] = ControllerError(...)` to inject a refusal. `delete_timer` and `run_timer` model
neither the route's frames nor its state: what a Timers screen shows next comes from the frame a test
delivers. The `controller` pytest fixture
supplies a fresh one per test.

**`resolved_enrollments`** is the one attribute that is state rather than a canned answer: the real
approve and deny routes resolve a request exactly once and answer `404` after, so the fake **burns**
each request id it resolves and reports every later answer of it as `False`. Seed the set to model a
request answered from another chat's copy of the prompt, or one that expired.

## Canned contract objects

Builders for the wire models keep tests readable: `make_env`, `ready_env`, `restarted_env`,
`failed_setup_env`, `env_issue`, `make_session`, `repo_item`,
`scored`, `make_client`, `make_enrollment`, `make_timer`, `timer_running`, `timer_success`,
`timer_failure`, and the prebuilt errors
(`admission_error`, `controller_down_error`, `name_conflict_error`, `invalid_config_error`,
`repo_cleanup_conflict_error`, `client_gone_error`, `timer_in_flight_error`). `sse_frame(kind,
payload)` and its seven shorthands — `state_frame_lines`, `gone_frame_lines`, `sessions_frame_lines`,
`notification_frame_lines`, `enrollment_frame_lines`, `timer_frame_lines`,
`timer_gone_frame_lines` — build the wire text a `FakeStream` attempt is
made of, including the blank line that ends a frame. Extend these rather than hand-building pydantic models inline.

`make_enrollment`'s default `request_id` is **22 characters** — the width `secrets.token_urlsafe(16)`
produces, which is the controller's own — so a test that addresses a button with it exercises the real
`callback_data` size rather than a convenient short one.

## Observing a flow *mid*-round-trip

Two hooks exist for the assertions that source order cannot make. Both fire **before** the answer
returns, so they observe the world as it was *during* the call.

- **`RecordingRequest.on_request`** — an async `(endpoint, payload) -> None` awaited after a Telegram
  call is recorded and before its canned answer. It models the one thing the harness otherwise hides:
  another coroutine running while a Telegram round-trip is in flight, exactly as the fleet
  subscription's own task interleaves a render with any handler `await`. `_interleave_frame` in
  `test_dispatcher.py` wraps it to deliver a frame from inside a chosen request, which is how a
  frame landing while a handler holds the chat's lock is driven.
- **`FakeController.on_call`** — a sync observer fired at the instant a controller call is made.
  Snapshotting the transport from inside it proves what had *already* gone to Telegram when the
  controller was called: the typed-input flows send nothing before the call, and the typing indicator has to be up
  **before** it, which final ordering alone cannot show. Every fake method records through
  `FakeController._record`, so a per-test override — one that adds an `await asyncio.sleep(...)` to
  fake a slow call, say — must call `self._record((...))` or it silently bypasses the observer.

A test that needs the typing indicator's *timing* shortens `TYPING_START_DELAY_SECONDS` and
`TYPING_INTERVAL_SECONDS` with `monkeypatch.setattr` (the `_fast_forward` helper) rather than sleeping
for real seconds.

## The trap: the default harness never yields

`RecordingRequest.do_request` awaits nothing unless `on_request` is set, so a default-harness flow runs
to completion **without ever yielding to the event loop**. Any assertion about a *background* task —
does it get scheduled? does it fire? — is therefore vacuous by default: the task simply never runs.
Give the transport an `on_request` that sleeps whenever the property under test depends on the loop
actually turning. That is what makes the "a fast action raises no typing action at all" test
discriminate the start delay rather than pass for free.

## The controller app, in process

`test_controller_app_crossapp.py` builds the real controller with
`kubecoder_controller.testing.build_controller_app(root=tmp_path)` and wraps it in
`httpx.ASGITransport` behind the bot's real `ControllerClient`. That module ships in the controller's
`src/`, not its `tests/`, specifically so a sibling subproject can import it; it needs **no cluster and
no network**, standing in-memory fakes in for the Kubernetes clients, the executor, git and the reclaim
sidecar. The returned `ControllerApp` bundle exposes `app`, `context`, `core`, `metadata_store`,
`config` and `settings`, so a test seeds envs through the metadata store and stubs the
**worker-proxied** services (the tunnel, the session ops) at `built.context.<service>.<method>` — a
targeted seam, never a new fake class. There is no session-list route left to drive this way: an env's
session set reaches the bot on the stream.

`ControllerClient` returns the parsed body and drops the response's status code, so a test that has to
pin *which* success code a handler chose passes `_drive(built, body, statuses=[...])`: the list is
filled by an httpx response event hook, which is the one seam that reaches the code without going
around the client.
