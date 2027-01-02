# Testing

What "covered" means for the bot, and which suite a change belongs in. The mechanics of the harness
are in [test-harness.md](test-harness.md).

The tests are **in-process integration tests**, not unit tests of a mock surface: a real
`telegram.Update` goes through the real PTB handler pipeline, and only the network is stubbed.

## The suites

All tests are flat under `bot/tests/`, and every one is a plain synchronous `def test_…` — there is no
`pytest-asyncio`; async bodies are nested closures run through `asyncio.run`.

| File                             | Covers                                                                     |
| -------------------------------- | -------------------------------------------------------------------------- |
| `test_dispatcher.py`             | Operator-visible behaviour end to end: what each chat holds after a send or a tap, the conversations, the gate, refusals, repaints and alerts. The largest suite by far. |
| `test_render.py`                 | The pure `render.py` functions — text, keyboards, callback data, budgets. No transport. |
| `test_controller_client.py`      | The surface-① client's request shaping and error mapping against `httpx.MockTransport`. |
| `test_controller_app_crossapp.py`| The same client against the **real controller app** in-process (below).     |
| `test_issue_detail_budgets_crossapp.py` | Every `EnvIssue.detail` the **real controller producers** write, against the render budgets that clamp them (below). |
| `test_stream.py`                 | `FleetSubscriber` — the connect sequence, frame parsing and dispatch, and the reconnect on every failure shape. |
| `test_fleet.py`                  | `FleetView` — the silent replacing seed, which observed changes alert, and the restart gate's outcomes. |
| `test_startup.py`                | The lifespan through FastAPI's `TestClient`: what boot starts and stops, that it sends nothing to any chat, and that nothing inbound answers but the probes. |
| `test_main.py`                   | The entrypoint: the bound on uvicorn's graceful shutdown, and a settings error refusing startup. |
| `test_health.py`                 | `/healthz` and `/readyz`, including the token-less offline boot.            |
| `test_state.py`                  | `BotState` — one live message per chat, latest wins, and what a handler's write leaves the repaint. |
| `test_stash.py`                  | The message-scoped stash slots, and moving them when a view lands on another message. |
| `test_harness.py`                | The fake Telegram itself: what a chat holds after sends, edits and deletes, and the edits it refuses. |
| `test_sessions.py`               | `SessionSets` and the two render-and-stash functions behind the session screens. |
| `test_timers.py`                 | `TimerSet` — which pushed change alerts, the seed's clear, the forget — and the Timers list's render-and-stash and its row resolution. |
| `test_config.py`                 | `load_settings` — defaults, the two chat-id lists and their strict parse, the refusal of an empty alerts list, an unset or blank manual address left to the controller, secret passthrough. |

`pytest` runs from the workspace root with `--import-mode=importlib`, so identically-named modules
coexist across apps with no `__init__.py`. Run this app's tests with `uv run pytest bot`, the whole
workspace with `uv run pytest`.

Most assertions carry their originating requirement or decision as a trailing comment tag (`BT-…`,
`TS-…`, `TC-…`, `CN-…`, `R1`/`R2`, a `DNNN`). Follow that when you add one — a bare assertion with no
traceable requirement is the one deleted by mistake later.

## Where a change gets its test

- **Operator-visible behaviour** — a send, a tap, a pushed frame → a `Driver` test in
  `test_dispatcher.py` asserting what the chat then holds, or the payload that put it there.
- **Pure rendering** → a `test_render.py` test on the `RenderedMessage`.
- **A new or changed controller call** → a `test_controller_client.py` case for its shaping *and* a
  `test_controller_app_crossapp.py` case for its route. A **removed** call takes its cases out of both,
  and out of `FakeController`.
- **A new `EnvIssue` producer in the controller, or a reword of one's `detail`** → a case in
  `test_issue_detail_budgets_crossapp.py` (below). A producer added without one fails that suite.
- **What a change *means* to the operator** — whether it alerts at all → `test_fleet.py`, where the
  decision is taken, rather than through a render.
- **The transport under the frames** — a reconnect condition → `test_stream.py`. A new frame *kind*
  needs both: a `test_stream.py` case that it parses and reaches its own handler, and a
  `test_dispatcher.py` case for what it renders.
- **Auth, config, state, health, boot** → the matching focused module.

A feature without a test is incomplete.

## The three controller boundaries

The controller is exercised three different ways on purpose, and none of them substitutes for another.

- **`FakeController`** stands in for the controller in every handler test. It is a hand-rolled fake
  with per-method canned results, a `calls` log for asserting *what was called with what*, and a
  `raise_on[method]` hook for injecting refusals. It keeps the controller's Kubernetes dependencies
  out of the bot's handler tests. Most of what it answers is the value the test itself set; what it
  *invents* is the outcome of a lifecycle mutation — `provisioning` for create, `starting` for start
  and reset, `stopping` for stop and kill, the echoed name for rename — and each of those is pinned
  against the real handler by the cross-app suite below. Rename invents no status: the real rename
  re-projects the env without moving it, so the fake echoes the new name onto the snapshot the test
  put in `by_id`.
- **`test_controller_client.py`** pins request/response *shaping* against `httpx.MockTransport`:
  method, URL, bearer header, request body, `problem+json` → `ControllerError`, the synthesised
  problem for a non-problem body, transport failures → `controller-unreachable`, and the
  404-on-delete-is-`None` special case.
- **`test_controller_app_crossapp.py`** drives the bot's real `ControllerClient` against the **real
  controller FastAPI app** over `httpx.ASGITransport`, asserting every method's route and HTTP verb
  against the actual handler — an error status fails the call on its own, since the client turns any
  4xx/5xx into a `ControllerError`. This catches the one class the mocked transport structurally
  cannot: a one-sided rename of a route or a status code. Where a handler *picks* between two success
  codes, both arms are asserted: stop and kill answer `200` when the env comes back `stopped` and
  `202` when it does not — a pod still up derives `stopping` — and start answers `200` when a ready
  pod already has it `running` and `202` when it stamps the op and submits the bring-up. Neither half
  of either pair can be flattened into the other unnoticed. The controller is a **dev-only**
  dependency of the bot for exactly this test — never a runtime one.

The cross-app test is additive, not a replacement: `MockTransport` still owns the error-mapping and
body-shaping cases, which the real app cannot be made to produce on demand.

## The other cross-app suite: producer prose against the render budgets

`test_issue_detail_budgets_crossapp.py` uses the same dev-only dependency for a different seam. It
imports the controller's `EnvIssue` producers themselves — not its app — and drives the real
`_clamp_escaped` at the real `_ISSUE_DETAIL_BUDGET` and `_STATUS_REASON_BUDGET`, so neither a
producer's prose nor a budget can move without one side noticing. Every construction site is
covered at its worst case: fixed text as written, a `cause`-interpolating one with a cause at
`CAUSE_CAP`, and the four whose variable part is uncapped both at their fixed prose's headroom and
past it, where the two-ended cut has to deliver the opening and the closing on its own
([length-budgets.md](ux/length-budgets.md)). The site list is counted off the controller's syntax
tree, so a producer added there with no case here turns the suite red naming the module.

It can only live on this side: the controller declares no dependency on the bot, so a
controller-side test could restate the two budgets and nothing more — which is exactly the drift
that leaves a producer's prose free to outgrow them.

## Faking policy

Fake only what the project does not control. The recorded Telegram transport is correct — Telegram is
external.

`FakeController` fakes a component the project *does* own, and stands as a deliberate, tracked and
**permanent** exception: surface ① is a boundary this repo specifies, and the fake keeps a cluster out
of the bot's handler suite. Both ways it could mislead are closed — it is built from the same
`kubecoder-contracts` models `ControllerClient` validates, so a contract change breaks it at
construction rather than in production, and the answers it invents are pinned above. Maintaining it
for new endpoints is fine. Do **not** introduce new fakes of other controlled components — the
cross-app test shows the alternative, and the controller's `kubecoder_controller.testing` module
exists to make that route cheap.
