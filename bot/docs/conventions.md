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
state and no display decision (D225), so the header word, the loudness and the standalone messages are
worked out here, against the fleet the bot holds.

The rest of the in-process state is ephemeral and disposable: in `BotState` (`state.py`), which
Telegram message renders which env per chat and which env list its card backs out to, which renders
an env list per chat and which of the two (plus the one lock every writer of that message holds),
which is showing one of an env's session screens and which one of the Timers screens; in
`SessionSets` (`sessions.py`), the session set the stream last pushed per env
([runtime/event-rendering.md](runtime/event-rendering.md)); and in `TimerSet` (`timers.py`), every
timer the stream pushed since the connect ([runtime/timers.md](runtime/timers.md)). Losing it on
restart costs the operator nothing they cannot recover by tapping **Envs** — see
[runtime/http-service.md](runtime/http-service.md) for what a restart does and does not restore. The
per-chat `/create` and rename workflow state lives in PTB's `ConversationHandler` and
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
| `messaging.py`         | The single send/edit path ([runtime/message-path.md](runtime/message-path.md)). |
| `render.py`            | Pure rendering — the whole `ux/` tree describes what it emits.           |
| `sessions.py`          | The pushed session set per env, and the two screens that render it ([runtime/event-rendering.md](runtime/event-rendering.md)). |
| `stash.py`             | The D146 stash primitives ([runtime/callback-data.md](runtime/callback-data.md)). |
| `state.py`             | `BotState` and its `SessionScreen` and `TimerClaim` dimensions.         |
| `timers.py`            | The held timers, which change announces, and the Timers list's render-and-stash ([runtime/timers.md](runtime/timers.md)). |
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
answer and nothing contacts Telegram or the controller. Tests and a no-token deploy rely on this, so
any new code reaching for `context.application` or `context.stream` must guard for `None`.

`build_application` stashes the five shared services on `application.bot_data` under `"controller"`,
`"state"`, `"settings"`, `"session_sets"` and `"timers"`; handlers reach them through the
`_controller(context)` / `_state(context)` / `_session_sets(context)` / `_timers(context)` accessors,
never a module global. It also disables PTB's `JobQueue` (`.job_queue(None)`) and, in
production, enables `AIORateLimiter` (PTB's built-in handling of Telegram's 429s) against the
configured API base. A `request=` argument replaces the transport for tests
([test-harness.md](test-harness.md)).

## Settings — all of it from the pod environment

`load_settings` (`config.py`) reads six variables and nothing else. The secret-backed ones are
ESO-materialised env vars; they never appear in code or a config file.

| Variable                       | Purpose                                                        |
| ------------------------------ | -------------------------------------------------------------- |
| `KUBECODER_BOT_TOKEN`          | The Telegram bot token. Unset ⇒ the offline boot above.        |
| `KUBECODER_CONTROLLER_URL`     | Surface ① base URL; defaults to `http://kubecoder-controller:8080`. |
| `KUBECODER_CLIENT_TOKEN`       | The bot's own surface ① credential, which the controller resolves to the named `bot` client. |
| `KUBECODER_ALLOWED_CHAT_IDS`   | CSV of authorised Telegram chat ids.                           |
| `KUBECODER_TELEGRAM_API_BASE`  | Telegram Bot API base; defaults to `https://api.telegram.org`.  |
| `KUBECODER_MANUAL_URL`         | The operator manual's public address, rendered onto the Deployment by the chart. Unset ⇒ the intro carries no manual pointer ([ux/navigation.md](ux/navigation.md)). |

`Settings` is a frozen dataclass, so a value read at boot is the value for the process lifetime.

### The chat-id allow-list is the single authority on who the bot talks to

`_parse_chat_ids` splits the CSV leniently: blanks and non-numeric junk are skipped, negative ids are
kept (Telegram group ids are negative, though only private chats pass the gate). The resulting
`frozenset` is used in exactly two places — the auth gate that admits an inbound update
([runtime/handler-topology.md](runtime/handler-topology.md)) and the broadcast target list for
everything the stream renders ([runtime/event-rendering.md](runtime/event-rendering.md)).

**Empty ⇒ the bot answers nobody and broadcasts to nobody.** That is the intended safe default for a
misconfigured deploy, not an edge case.

Note what is *absent*: there is no Headlamp URL and no per-env configuration. The setup-failed logs
link rides the env snapshot ([ux/env-card.md](ux/env-card.md)); what the intro does with the manual
address is [ux/navigation.md](ux/navigation.md).
