# The adapter contract and the runtime wiring

What the bot is allowed to be, and how the pieces are assembled at startup. Everything else in this
scope is a consequence of the two rules on this page.

## The bot is a pure adapter over surface ① (D017)

It is a Telegram menu adapter built on **python-telegram-bot** (PTB, D062). Everything it does with
the controller runs over surface ① and is **dialled by the bot**: the REST calls it makes, and the
fleet-wide state stream it subscribes to ([runtime/fleet-subscription.md](runtime/fleet-subscription.md)).
Nothing dials the bot — its own inbound HTTP is its health probes. It **never** talks to the worker.

It therefore holds:

- **No business config.** Every setting below is operational or a secret; nothing about
  environments, profiles or manifests is configured here.
- **No durable state.** What it knows of an environment is the controller's own projection, held in
  memory and re-read whole from `GET /environments` on every connect
  ([runtime/fleet-view.md](runtime/fleet-view.md)); its Claude Code session set is held the same way
  and re-seeded off the stream itself
  ([runtime/fleet-subscription.md](runtime/fleet-subscription.md)). There is nothing on disk and
  nothing to rebuild; the controller stays the sole source of truth.
- **No second source of truth for presentation.** `render.py` is pure — data in, a
  `RenderedMessage` out — so the whole presentation layer is testable without a transport.

What the adapter rule does **not** forbid is deciding what the operator is told. The controller pushes
state and no display decision (D225), so which changes alert the operator, and how loudly, is worked
out here, against the fleet the bot holds.

The rest of the in-process state is ephemeral and disposable: in `BotState` (`state.py`), each UI
chat's live message, the view it shows and the lock its two writers share
([runtime/live-message.md](runtime/live-message.md)); in `SessionSets` (`sessions.py`), the session set the stream last pushed per env
([runtime/event-rendering.md](runtime/event-rendering.md)); and in `TimerSet` (`timers.py`), every
timer the stream pushed since the connect ([runtime/timers.md](runtime/timers.md)). Losing it on
restart costs the operator nothing they cannot recover by tapping **Envs** — see
[runtime/http-service.md](runtime/http-service.md) for what a restart does and does not restore. The
per-chat create and rename workflow state lives in PTB's `ConversationHandler` and
`context.chat_data`, not in `BotState`.

## Module map

| Module                 | Owns                                                                    |
| ---------------------- | ----------------------------------------------------------------------- |
| `main.py`              | The entrypoint: load settings, wire the runtime, serve on `:8080`.       |
| `config.py`            | `Settings` and `load_settings` — the pod environment, nothing else.      |
| `context.py`           | `BotContext`, `build_application`, `build_context`.                      |
| `app.py`               | The FastAPI app: lifespan and health probes ([runtime/http-service.md](runtime/http-service.md)). |
| `handlers.py`          | The PTB handler layer ([runtime/handler-topology.md](runtime/handler-topology.md)). |
| `controller_client.py` | Surface ① ([runtime/controller-client.md](runtime/controller-client.md)). |
| `stream.py`            | The fleet subscription ([runtime/fleet-subscription.md](runtime/fleet-subscription.md)). |
| `fleet.py`             | The held fleet and what a change means ([runtime/fleet-view.md](runtime/fleet-view.md)). |
| `events.py`            | Rendering pushed state ([runtime/event-rendering.md](runtime/event-rendering.md)). |
| `messaging.py`         | The outbound path: send, edit, delete, alert ([runtime/message-path.md](runtime/message-path.md)). |
| `render.py`            | Pure rendering — the whole `ux/` tree describes what it emits.           |
| `sessions.py`          | The pushed session set per env, and the two screens that render it ([runtime/event-rendering.md](runtime/event-rendering.md)). |
| `stash.py`             | The D146 stash primitives ([runtime/callback-data.md](runtime/callback-data.md)). |
| `state.py`             | `BotState`: each UI chat's live message and its view ([runtime/live-message.md](runtime/live-message.md)). |
| `timers.py`            | The held timers, which change alerts, and the Timers list's render-and-stash ([runtime/timers.md](runtime/timers.md)). |
| `typing_indicator.py`  | `with_typing` ([runtime/typing-indicator.md](runtime/typing-indicator.md)). |

## `BotContext` and the offline-boot rule

`build_context(settings)` (`context.py`) assembles the runtime: the `Settings`, one shared
`httpx.AsyncClient` wrapped in a `ControllerClient`, a `BotState`, a `SessionSets` and a
`TimerSet` — two stores the handler layer renders from and the `EventRenderer` folds each pushed
frame into — the PTB `Application`, and the `FleetSubscriber`, which owns the `EventRenderer` it
feeds, so nothing else holds one. `main.py` hands the result to `create_app` and runs uvicorn on
`:8080`.

**The `Application` and the subscription are built only when `bot_token` is set.** A token-less boot
leaves both `None` and `enable_polling` `False`, so the service still starts — the health probes
answer and nothing contacts Telegram or the controller. The settings are read first all the same, so
a token-less boot still needs its alerts list (below). Tests and a no-token deploy rely on this, so
any new code reaching for `context.application` or `context.stream` must guard for `None`.

`build_application` stashes the five shared services on `application.bot_data` under `"controller"`,
`"state"`, `"settings"`, `"session_sets"` and `"timers"`; handlers reach them through the
`_controller(context)` / `_state(context)` / `_session_sets(context)` / `_timers(context)` accessors,
never a module global. It also disables PTB's `JobQueue` (`.job_queue(None)`) and, in
production, enables `AIORateLimiter` (PTB's built-in handling of Telegram's 429s) against the
configured API base. A `request=` argument replaces the transport for tests
([test-harness.md](test-harness.md)).

## Settings — all of it from the pod environment

`load_settings` (`config.py`) reads seven variables and nothing else. The secret-backed ones are
ESO-materialised env vars; they never appear in code or a config file.

| Variable                       | Purpose                                                        |
| ------------------------------ | -------------------------------------------------------------- |
| `KUBECODER_BOT_TOKEN`          | The Telegram bot token. Unset ⇒ the offline boot above.        |
| `KUBECODER_CONTROLLER_URL`     | Surface ① base URL; defaults to `http://kubecoder-controller:8080`. |
| `KUBECODER_CLIENT_TOKEN`       | The bot's own surface ① credential, which the controller resolves to the named `bot` client. |
| `KUBECODER_ALLOWED_CHAT_IDS`   | CSV of the UI chats' ids.                                      |
| `KUBECODER_ALERT_CHAT_IDS`     | CSV of the alerts chats' ids. Empty ⇒ the bot refuses to start. |
| `KUBECODER_TELEGRAM_API_BASE`  | Telegram Bot API base; defaults to `https://api.telegram.org`.  |
| `KUBECODER_MANUAL_URL`         | The operator manual's public address, which the chart renders from the controller's `externalBaseUrl`; the `/start` welcome links it ([ux/navigation.md](ux/navigation.md)). Unset or blank ⇒ the bot refuses to start. |

`Settings` is a frozen dataclass, so a value read at boot is the value for the process lifetime.

### Two chat roles, two static lists (D285)

The operator ruled that the bot serves two kinds of chat. A **UI chat** shows the UI that can be
reached from Home and nothing else — one live message, repainted as the fleet moves
([runtime/live-message.md](runtime/live-message.md), D286). An **alerts chat** gets every push that
needs the operator's attention, as an alert, and no UI
([runtime/event-rendering.md](runtime/event-rendering.md)): since it shows no env screen, no alert
carries a control that opens one, and an env starting, stopping or coming up is no alert at all. The
lists are the bot's static configuration — two chat-id lists in the pod environment, the chart's
`bot.allowedChatIds` and `bot.alertChatIds`, with no in-bot flow that sets them. One id may sit in
both lists, for an operator who would rather have one chat than two: a private chat there holds both
roles, a group the alerts role only, since the UI gate admits private chats alone.

`_parse_chat_ids` parses both lists the same way, strictly: blanks between commas are skipped, and
any other entry that is not an integer raises `SettingsError` naming the variable and the entry, so
the bot refuses to start rather than run on a list shorter than the one configured. Negative ids are
kept: Telegram group ids are negative.

**The allow-list is the UI gate.** An allow-listed private chat passes the input gate whole
([runtime/handler-topology.md](runtime/handler-topology.md)). The list also names who may tap an
alert's buttons — a private chat's id is its user's id — so an alerts chat, a group included, passes
the gate for an allow-listed user's tap on an alert button and for nothing else. **Empty ⇒ the bot
answers nobody.** That is the intended safe default for a misconfigured deploy, not an edge case.

**The alerts list is where every alert goes** ([runtime/event-rendering.md](runtime/event-rendering.md)).
**Empty ⇒ the bot refuses to start** (`load_settings` raises, and `main.py` exits
`refusing to start: …`): an alert with nowhere to go would be lost.

**The manual address is required.** Unset or blank, the bot refuses to start the same way: the
`/start` welcome's signed-off copy has no wording without the link.

Note what is *absent*: there is no Headlamp URL and no per-env configuration. The setup-failed logs
link rides the env snapshot ([ux/env-card.md](ux/env-card.md)).
