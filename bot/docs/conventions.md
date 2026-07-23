# Conventions

The bot's structural conventions, each grounded in a real file under
`bot/src/kubecoder_bot/`. The governing principle: the bot is a **pure adapter** (D017/D040)
— it holds no env state, reconciles from the controller (D024), and renders a click-first
menu UI. It calls surface ① (controller REST) outbound and exposes surface ② (`/callbacks`)
inbound; it **never** talks to the worker.

## Runtime wiring (`context.py` + `main.py`)

- `BotContext` (`context.py`) is the wired-together runtime: `settings`, the
  `ControllerClient`, the bot-global `BotState`, the PTB `Application` (or `None`), the
  `EventRenderer` (or `None`), and the `enable_polling` flag. `build_context(settings)`
  constructs it; `main.py` loads settings, builds the context, creates the FastAPI app, and
  serves on `:8080`.
- **Offline boot rule:** the PTB `Application` and `EventRenderer` are built only when a bot
  token is configured. A token-less boot leaves them `None` so the service still starts
  (health + the offline sink) without contacting Telegram — relied on by tests and a no-token
  deploy. Preserve this; anything that assumes a non-`None` `Application` must guard on it
  (see `app.py`'s lifespan and `/readyz`).
- Shared services are stashed on `application.bot_data` at build time (`build_application`):
  `"controller"`, `"state"`, `"settings"`. Handlers reach them via `context.bot_data[...]`
  through the `_controller(context)` / `_state(context)` accessors — never via globals.
- `AIORateLimiter` is enabled at build time in production (handles Telegram 429s); tests
  inject a recording transport instead. The `JobQueue` is disabled (`.job_queue(None)`).

## PTB handler topology (`handlers.py`)

`register_handlers(application)` wires the whole topology — match this ordering when adding
handlers (PTB tries handlers in registration order, and groups run lowest-first):

- **Auth gate**, group `-1`: a `TypeHandler(Update, auth_gate)` that runs before everything.
  It allows only a **private** chat whose id is in `settings.allowed_chat_ids` and raises
  `ApplicationHandlerStop` for everyone else, so an unauthorised update produces **no**
  outbound calls (R5/AC6). DM-only — no group chats.
- **The create + rename `ConversationHandler`** is **one** handler carrying **both** states
  `AWAITING_REPO` (create) and `AWAITING_NAME` (rename), folded together so a mid-rename `Create`
  tap is a plain reentry of the same conversation rather than a cross-conversation handoff (R6 —
  no PTB-private state poke, no module global, no registration-order constraint). Entry points:
  the `/create` command, the `m:create` tap, the `Create` action-bar label
  (`MessageHandler(Regex("^Create$"))`), and the `ren:` Rename tap
  (`CallbackQueryHandler(pattern="^ren:")` → `AWAITING_NAME`). Under `allow_reentry=True` PTB checks
  the entry points **before** the current state's handlers, so a `Create` tap **mid-rename** ENDs
  the rename and enters create (`create_entry` drops the rename stash) with **no** cross-conversation
  poke; a `Create` tap mid-create re-enters. `AWAITING_REPO` holds the typed fuzzy search
  (`MessageHandler` whose filter **excludes the three action-bar labels** — `TEXT & ~COMMAND &
  ~Regex("^(Create|Envs|Capacity)$")` — so a tap is never swallowed as a query), the
  `^rok:`/`^rbk$`/`^r:` callback handlers; `AWAITING_NAME` holds the typed-name capture (same
  label exclusion), the `^renclr:` Clear, and the `^e:` « Back. Shared fallbacks: `/start`,
  `/help`, `m:help` → intro (`workflow_cancel`, dropping **both** workflow stashes), plus a
  `MessageHandler(Regex("^(Envs|Capacity)$"))` that **abandons** the active create/rename and runs
  the hub action (`action_hub_abandon`). `allow_reentry=True`, `per_message=False` (the PTB
  mixed-handler warning is deliberately suppressed in a `warnings.catch_warnings()` block — keep
  that comment). A completed rename edits the detail card in place and then re-surfaces the
  persistent action bar via a separate, **untracked** fresh message (an edit cannot carry a reply
  keyboard), leaving the tracked detail card intact (R11).
- **Commands:** `/start` + `/help` → intro, `/ls`, `/capacity`.
- **Action-bar hub taps** (`MessageHandler(Regex("^(Envs|Capacity)$"))`) registered **before**
  the idle-text catch-all so an idle Envs/Capacity tap routes to its hub action (= `/ls` /
  `/capacity`) rather than re-dumping the intro. Create from idle is the conversation entry_point.
- **One catch-all `CallbackQueryHandler(on_callback)`** for every per-env button and the
  remaining menu taps (`m:create` / `r:` / `rok:` / `rbk` are owned by the conversation and
  never reach here).
- **Idle text** (`MessageHandler(TEXT & ~COMMAND)`) and an **unknown-command** handler both
  re-dump the intro (R1). They are registered last so specific handlers win.

The entry surface is the **persistent reply-keyboard action bar** (Create / Envs / Capacity),
carried by the intro — there is no native `/` command menu (`set_my_commands` is not called).
Startup instead **clears** any stale `/`-menu left by an earlier build (`delete_my_commands`,
idempotent) and sets the bot's profile chrome (`set_my_description` + `set_my_short_description`);
all three are cosmetic and non-fatal (log on failure, never block boot — R8). See
[ux/navigation.md](ux/navigation.md).

## The dispatcher / callback-data pattern (`handlers.py` + `render.py`)

- Every actionable thing is an inline button carrying compact `callback_data` of the form
  `<verb>:<arg>`, **≤64 bytes** (Telegram's limit). Verbs are short constants in `render.py`
  (`CB_MENU="m"`, `CB_ENV="e"`, `CB_STOP="stop"`, `CB_DELETE`/`CB_DELETE_OK`, `CB_TUNNEL*`,
  …); build data with `render.cb(verb, arg)` and buttons with `render.button(text, data)`.
- **The 64-byte limit is enforced at construction, not asserted in prose** (D146). `render.cb` /
  `render.cb2` route through `_guard_callback_data`, which **raises** on any value over
  `CALLBACK_DATA_MAX` UTF-8 bytes — a universal backstop so an over-limit `callback_data` fails
  loudly instead of silently producing an unrenderable button. It provably never fires on a real
  button: every single-arg `cb` verb is ≤64 bytes at the max controller-minted env id (57 chars =
  a 50-char slug + `-<6hex>`), and every two-argument button is bounded by the token addressing
  below.
- Repo picks are addressed **by a per-render generation token + index** into the chat's ephemeral
  candidate list (repo names are long): the button is `r:<gentoken>:<index>` (and the confirm's
  `rok:<gentoken>:<index>` / `rbk:<gentoken>`), and each picker render stashes its candidate list —
  with its title — under a **fresh** `gentoken` in `context.chat_data[_CANDIDATES]`, a single-entry
  `{gentoken: (candidates, title)}` stash each render **replaces wholesale**. `pick_repo` /
  `confirm_create` / `confirm_back` resolve via the token, so a tap carrying a **superseded**
  generation's token misses and degrades to a create restart instead of resolving its old index
  against a rewritten list and creating the wrong repo (#269, closed with the D146 mechanism below).
  Single-arg env actions embed the bounded `envId` directly (`e:<envId>`, `stop:<envId>`, …).

### Two-argument `callback_data` — `<verb>:<envtok>:<index>` + a token-keyed stash (D146)

The env sub-item actions (session stop/clear + their confirms, the launch-cwd pick — the five `cb2`
verbs) address an item **within** an env. Embedding the env id inline (`<verb>:<envId>:<sub>`)
overflows 64 bytes at a max-slug env id and a single-slot stash would let a stale tap resolve to the
**wrong env**. Instead (`render.cb2`):

- The button carries `<verb>:<envtok>:<index>`, where `envtok = render.envtok(env_id)` is a short
  (`_ENVTOK_HEX`-wide) hash prefix of the **full** env id and `index` addresses the list the
  operator saw. The env id is **out** of the `callback_data`, so it never overflows. The token width
  is a **safety** lever (a collision would reintroduce the wrong-env risk), so the bare 6-hex env-id
  suffix — which two envs can share — is deliberately not used.
- Each rendered list stashes `envtok → (env_id, items)` in `context.chat_data` under a per-flow key
  (`_SESSION_STASH`, `_CWD_CANDIDATES`) — a **dict keyed by the token**, bounded LRU (`_stash_put` /
  `_stash_get` in `handlers.py`).
- Resolution looks the callback's token up: a **hit** yields that env's `(env_id, items)` and the
  index into the list the operator saw (not a fresh GET, which could reorder sessions and act on the
  wrong item), and the name/identity is handed to the controller intact. A **miss** (stale /
  evicted / post-bot-restart — the in-memory `chat_data` is gone, and the token can't recover the
  env id) degrades to a **non-env-specific recovery** (`render.view_expired()` — a terminal line +
  an Envs control) and **never acts on another env**. A hit with an out-of-range index degrades
  **within** that env (re-render its list / a "gone" terminal).
- The dispatcher still peels `verb` then partitions the `arg` on the next colon — the arg is now
  `envtok:index`, so the colon-partition **mechanism** is unchanged. Single-arg `cb` verbs and the
  env-id-inline entry points (`ses:<envId>`, reached before any stash exists) are unchanged.

**The /create repo picker uses this same token-keyed, miss-degrades mechanism**, with one
difference the create flow forces. It has **no env yet**, so its key is not an `envtok` (a hash of a
live env id) but a **per-render generation token** — a fresh random hex minted on each picker render
(`create_entry`, `search_repos`, via `_stash_candidates`). And where the env stashes accumulate one
live entry per env (a stale tap for a still-stashed env resolves correctly), the create stash keeps
only the **current** generation: each render replaces `_CANDIDATES` wholesale, so a superseded
picker's tap **misses** and degrades to a create restart rather than resolving its old index against
the rewritten list (#269). Same `_stash_get` lookup and the same explicit `0 <= i < len` bounds
guard against a negative-index wrap; only the token source and the single-generation retention
differ. The back tap carries the token alone (`rbk:<gentoken>`) so it re-renders the same
generation, and misses when stale.

**A third flow used to be here and is not any more.** The dead-weight cleanup addressed one copy of
one env (`dw`/`dwok`/`dwbk` + `_DEADWEIGHT_STASH`), which is why it needed all of this: the copy's
on-disk `location` is an unbounded path and could not ride the `callback_data`. D165 replaced it
with an env-level **bulk** cleanup, which has nothing to select — so its `Clean up` button is a
plain single-arg `cln:<envId>`, and the stale-tap hazard is closed by construction (the env id is
*in* the data) rather than by a token lookup. The scope of this decision narrowed with it; the
session and launch-cwd flows above are untouched.
- `on_callback` **acks first** — via `_ack(query)`, a **best-effort** `query.answer()` that
  swallows failure (a stale/already-answered query or a transport slip) so the ack is never
  load-bearing: the owning handler acks **exactly once** and a delegated restart re-entering
  `create_entry` passes `already_answered=True` rather than double-answering (R4). It then
  partitions `query.data` into `(verb, arg)` and routes through `_dispatch_callback`, which
  is a flat `if verb == render.CB_*` ladder. A `ControllerError` raised inside is caught at
  the `on_callback` level and rendered inline by `_refuse`. Add a new action by adding a
  `CB_*` constant + a `_dispatch_callback` branch + the render — don't grow a second router.
- **Typed-command / hub-tap paths catch too (R1).** `cmd_ls` / `cmd_capacity` / `action_hub`
  wrap their work in the same `except ControllerError → _refuse`, so a controller-down call there
  surfaces operator-visible feedback instead of a bare traceback. As a final net, a **last-resort
  PTB error handler** (`on_error`, registered via `add_error_handler`) posts a generic "something
  went wrong" for any otherwise-unhandled exception — the catch that the typed `ControllerError`
  handlers miss.

### The typing indicator on long-running calls (`typing_indicator.py`)

Telegram's typing chat action is held up for the duration of every operator action that can reach
the controller — typed **and** tapped — **once that action has been running long enough to be worth
signalling**. Two facts from the Bot API drive the whole design (quoted verbatim in PTB's
`Bot.send_chat_action` docstring, `telegram/_bot.py`): the status "is set for **5 seconds or less**
(**when a message arrives from your bot, Telegram clients clear its typing status**)", and Telegram
"only recommends using this method when a response will take a **noticeable** amount of time". So
there is **no way to take the action down early** — and the edit that answers most taps is not a
message arrival that would clear it. The rule:

- **One shared helper, one seam.** `with_typing` decorates the **handler entry point**, not the
  controller call. `_controller(context)` returns a client holding neither the `Bot` nor a
  `chat_id`, so the couple of dozen individual call sites cannot be wrapped from inside it; every function PTB
  routes an update to has both in hand. `on_callback` and `action_hub` are chokepoints — wrapping
  `on_callback` covers the whole `_dispatch_callback` verb table in one place — and the rest are
  the conversation handlers and the two commands. A 22nd controller call added behind an existing
  entry point inherits the indicator with no new wrap.
- **Decorated:** `create_entry`, `search_repos`, `pick_repo`, `confirm_create`, `confirm_back`,
  `rename_entry`, `rename_capture`, `rename_clear`, `rename_cancel`, `cmd_ls`, `cmd_capacity`,
  `action_hub` (which `action_hub_abandon` delegates to), `on_callback`.
- **Deliberately not:** `show_intro`, `idle_text`, `workflow_cancel`, `auth_gate`, `on_error` —
  they make **no** controller call, so there is nothing to wait for. Nor `events.py`: the
  surface-② renderer is driven by the `/callbacks` sink, not by an operator action, so nobody is
  waiting on it.
- **Nothing is sent for `TYPING_START_DELAY_SECONDS` (0.75s).** A fast action finishes first and
  raises **no** indicator at all. This is not a nicety — since the action cannot be taken down
  early, one raised for a 200ms tap would strand a *typing…* line in the header for the rest of the
  ~5s window with nothing running, which is the misleading-feedback class §3 exists to remove. It
  also settles the D173 interaction: the typed flows fresh-send their "Searching…" / "Renaming…"
  placeholder **before** the controller call, and a message from the bot clears the status — so an
  action raised ahead of that placeholder would be wiped by it, leaving the flagship 15-second
  search with no animation until the next tick. The delay puts the first action well after the
  placeholder has landed. And because nothing is awaited before the handler runs, a tap's
  `answerCallbackQuery` is no longer held behind a chat-action round-trip.
- **Cadence.** Once raised, the action is re-issued every `TYPING_INTERVAL_SECONDS` (4s), just
  inside the ~5s expiry, until the call finishes — a 15-second search keeps the animation up for the
  rest of the call rather than its first five seconds. The ticker is plain `asyncio` because the
  `JobQueue` is disabled; tests shorten both module constants rather than sleeping for real seconds.
- **Best-effort, never load-bearing** (the `_ack` posture): a `sendChatAction` failure is swallowed
  and logged at debug. **Always cancelled and reaped** in a `finally`, so no ticker outlives its
  call on any path — return, `ControllerError`, or an exception that reaches `on_error`.
- **Re-entrant.** `pick_repo` / `confirm_back` delegate to `create_entry` and `action_hub_abandon`
  to `action_hub`, so a nested wrap must not stack a second ticker. `_ACTIVE`, set by the outermost
  wrap, makes the inner one pass straight through.
- **`_ACTIVE` is a `ContextVar` but NOT per-update-scoped — do not rely on it being one.** With
  `concurrent_updates` unset PTB awaits every update inline in its one long-lived update-fetcher
  task (`Application.__update_fetcher`'s `else` branch), so all updates share a single
  `contextvars.Context`; per-update isolation is what the *rejected* concurrent configuration would
  have given. It is effectively a process-lifetime flag, narrowed to one action solely by the
  wrapper's `finally` — so a flag left set is a **silent, pod-lifetime** failure: every later action
  takes the re-entrancy pass-through, no indicator is ever raised again, and nothing is logged.
  The wrapper is therefore written so that integrity is **structural, not conventional**: the
  `set()` and its reset bracket everything in one `try`/`finally`, the ticker's creation included,
  and the region between the `set()` and the `try` is empty (`ticker` is pre-bound *above* the
  `set()` to keep it that way). Note the hazard is **raising, not awaiting** — an ordinary
  `Exception` from a non-awaiting statement placed in that region would wedge the flag just as
  surely as a `BaseException` from an awaited one. Two tests pin the release, one per exception
  class: `test_a_raise_while_starting_the_indicator_does_not_wedge_the_guard` (an `Exception`
  raised before the handler runs at all) and
  `test_a_cancelled_action_does_not_wedge_the_re_entrancy_guard` (a `CancelledError` from inside
  the handler). Both assert a *subsequent* action still gets an indicator.
- **`concurrent_updates` stays unset.** The ticker does not need it — the long call is `await`ed
  inside the handler, so the loop is free and the ticker task runs normally. Enabling it would
  change the ordering the conversation state, the `chat_data` stashes (D146) and `events.py`'s
  per-env serialization rely on.

## The controller client (`controller_client.py`)

- `ControllerClient` wraps one shared `httpx.AsyncClient` (15s timeout,
  `CONTROLLER_TIMEOUT_SECONDS`), prefixes `base_url`, and sends `Authorization: Bearer
  <api_token>` when a token is set. Every method returns the shared **wire-contract models
  verbatim** (`Environment`, `TunnelStatus`, `RepoItem`, `CapacityView`, …) — the bot does
  no remodelling.
- Non-2xx → `ControllerError(status, Problem)` (problem+json parsed; non-problem bodies
  synthesised). A **transport failure** (`httpx.RequestError` — connection refused, DNS failure,
  a read-timeout on the 15s timeout) never produced a status, so `_request` wraps it into a
  `ControllerError` carrying a synthesised `controller-unreachable` `Problem` (`_transport_error`,
  R1) — a controller that is down renders inline via the same `_refuse` path, never a bare
  traceback. `delete_environment` treats 404 as success → returns `None` (controller-api.md). This
  is the **only** place HTTP-to-controller logic lives; handlers call typed methods, never raw
  httpx.

## Render / state separation

- **`render.py` is pure** — every function takes data and returns a `RenderedMessage`
  (text + button rows), no I/O, no state, so it's trivially unit-testable. All HTML is
  `parse_mode=HTML`; interpolate untrusted values through `render.esc(...)`
  (`html.escape`). Synchronous refusals render via `render.refusal(problem)` (R6).
- **`messaging.send_or_edit`** is the single send/edit path shared by handlers and the event
  renderer: edit a tracked `message_id` in place (button navigation / lifecycle edits) or
  send fresh (typed commands / broadcasts). A **fresh send carries exactly one** of {the
  persistent reply keyboard, an inline keyboard, nothing}: if `RenderedMessage.reply_keyboard`
  is set (only `intro()` does) it attaches that `ReplyKeyboardMarkup`, else its rows wrap in an
  `InlineKeyboardMarkup`, else `None`. A reply keyboard is invalid on `editMessageText`, so the
  **edit path never attaches one** (it relies on the keyboard already being persistent). It
  disables link previews and swallows Telegram's "message is not modified" no-op.
- **`disable_notification`** is a default-**loud** flag on `send_or_edit`, applied only on the
  fresh send (edits inherently never notify): the **surface-② lifecycle broadcast** passes silent
  for every event except `environment.error` (loud), `agent.notification` passes loud, and **every
  handler-driven fresh send keeps the default and stays loud**. Only `events.py` ever computes a
  silent value — handlers never pass the flag.
- **`state.py` (`BotState`)** holds only ephemeral, disposable in-memory state: env→message
  tracking (so a lifecycle event edits the right message per chat) and a bounded seen-event
  set for de-dup. Losing it on restart is harmless — the bot reconciles from the controller.
  The `/create` workflow state lives in PTB's `ConversationHandler` + `context.chat_data`,
  **not** here.

## Reconcile-from-controller + the surface-② sink (`app.py` + `events.py`)

- On startup (when polling), the lifespan calls `reconcile(controller)` (`context.py`) —
  a `GET /environments` to be consistent after downtime (R7/D024). It does **not** broadcast
  the snapshot (that would be noise); `/ls` + subsequent events render the live picture.
- `POST /callbacks` (`app.py`) is surface ②: validate the shared `callback_secret` first
  (401 on bad/absent, constant-time compare), validate the `EventEnvelope` (400 on
  malformed), de-dup by event `id` via `state.mark_seen` (at-least-once delivery, D025), then
  **ack fast** and render in a `BackgroundTask` so a slow Telegram call never makes the
  controller think delivery failed. Health probes (`/healthz`, `/readyz`) are unauthenticated;
  `/readyz` is 503 only if the bot is meant to be polling but its updater has died.
- `EventRenderer.handle_event` (`events.py`) edits the env's tracked message(s) in place, or
  broadcasts a fresh message to every allow-listed chat for an env it hasn't rendered yet
  (then tracks it). One chat failing must not block the rest (per-chat `except`/log). The
  `deleted` event edits + untracks and never broadcasts.

### Ordered, at-most-latest rendering per env (D142)

Surface ② is declared **at-least-once and unordered** (`api/controller-events.md`): the controller
posts each event, waits for the bot's 2xx, then posts the next, and the `/callbacks` sink renders
each event in its **own** background task — so two events for one env can render concurrently and out
of order. `EventRenderer` imposes an ordered display **at the edge, per env**:

- **Serialize per env.** A per-env `asyncio.Lock` (`self._env_locks`, keyed on `env_id`) guards the
  whole render for a lifecycle event, so two events for one env never render concurrently. Different
  envs take different locks and still render concurrently — the serialization is per env, **not**
  global.
- **Drop stale-by-time.** A per-env high-water mark (`self._last_rendered`, keyed on `env_id`) holds
  the last rendered `EventEnvelope.time`; an event whose `time` is **strictly older** is dropped
  inside the same critical section as the compare (so two tasks can't both pass the check before
  either renders). `stopping`→`stopped` renders in order; a late `stopping` never overwrites
  `stopped`. Equal times and the first event for an env render normally. No contract change — the
  timestamp is already on every envelope.
- The high-water mark is **not** cleared on `deleted`. It is a timestamp, so a genuinely new env
  (env ids carry a fresh random suffix — never reused) always has a newer time and is never blocked;
  clearing it would let a stale post-`deleted` event re-render, the exact out-of-order this fixes.
- `agent.notification` is a standalone broadcast, **outside** this ordering: it is its own message,
  not a lifecycle-state snapshot, so it is never dropped by the tracked-edit high-water.

### Degraded notification delivery (R2)

`agent.notification` carries the agent's text **verbatim** so its own Telegram HTML renders
(`render.agent_notification`). `EventRenderer._broadcast_notification` sends that verbatim first; on
a Telegram `BadRequest` — malformed markup or an over-length body — it re-sends the message
HTML-escaped as plain text, clamped to `_NOTIFICATION_BUDGET`
(`render.agent_notification_degraded`), so a broken ping arrives **degraded** rather than being lost.
The degrade is per chat (a chat that took the verbatim send never sees the fallback); a well-formed,
in-budget notification is never escaped. Bot-rendered broadcasts (the issues notification) are
already escaped + budgeted and are not the degrade target — they keep the plain `_broadcast_fresh`.

## Config + chat-id gating (`config.py`)

- All config is read from the pod environment in `load_settings` — the bot holds **no**
  business config (D017/D040). Keys: `KUBECODER_BOT_TOKEN`, `KUBECODER_CONTROLLER_URL`,
  `KUBECODER_API_TOKEN`, `KUBECODER_CALLBACK_SECRET`, `KUBECODER_ALLOWED_CHAT_IDS`, and
  `KUBECODER_TELEGRAM_API_BASE`. Secrets are ESO-materialised env vars — **never** in code or
  config files. Note what is *not* here: the setup-failed Headlamp link is not configured on the
  bot at all — it rides the env snapshot as `logsUrl`, derived by the controller (D171, see
  [ux/status-formatting.md](ux/status-formatting.md)).
- `KUBECODER_ALLOWED_CHAT_IDS` is a CSV of ints parsed leniently (blanks/junk skipped,
  negative ids kept). **Empty ⇒ the bot answers nobody** — a safe default. Multiple chat ids
  are supported (R5/Q013). This frozenset is the single source of truth for the auth gate and
  for event broadcast targets.
