# The PTB handler topology

Which handler claims which inbound update. `register_handlers(application)` (`handlers.py`) wires
the whole thing in one function, and **registration order is load-bearing** — PTB runs groups
lowest-first and, within a group, tries handlers in registration order.

## The order, as registered

1. **The input gate**, group `-2`: a `TypeHandler(Update, auth_gate)` that runs before every other
   handler. A UI chat — a **private** chat whose id is in `settings.allowed_chat_ids` — passes whole.
   An alerts chat (`settings.alert_chat_ids`), private or a group, passes only a tap on an alert's
   button (`cln:`, `enrok:`, `enrno:`) by a user whose id is on the allow-list; any other tap there is
   acked and does nothing, and anything else is dropped. Everything the gate drops raises
   `ApplicationHandlerStop`, so an update from a chat in neither list produces no outbound Telegram
   or controller call at all.
2. **The alert buttons**, group `-1`: `CallbackQueryHandler(alert_button)` on those three verbs, in
   any chat the gate let the tap through — an alerts chat, or a UI chat's own older alerts. It calls
   the controller and edits the tapped alert with the outcome: a cleanup alert re-rendered from the
   returned env, an enrollment alert into its button-less terminal — `closed` when the controller no
   longer holds the request pending, which the client reports as `False` rather than as a refusal
   ([controller-client.md](controller-client.md)). It then raises `ApplicationHandlerStop`, so the
   tap reaches no conversation and leaves the chat's live message as it is.
3. **The merged create + rename `ConversationHandler`** (below).
4. **`/start`** → `start`: the keyboard carrier, kept, then Home below it
   ([../ux/navigation.md](../ux/navigation.md)). It is the bot's one command.
5. **The idle action-bar hub presses** — `MessageHandler(Regex("^(Envs|Home)$"))` → `action_hub`,
   registered *before* the idle catch-all so a label routes to its hub action instead of re-sending
   the live view. `Create` from idle is claimed by the conversation's entry point instead.
6. **The catch-all `CallbackQueryHandler(on_callback)`** — every per-env button and the remaining
   menu taps. A **live** conversation claims every callback query before this one: its own verbs
   (`m:create`, `r:`, `rok:`, `rbk:`, `ren:`, `renclr:`, and `e:` in `AWAITING_NAME`) by pattern, and
   everything else through the pattern-less fallback below — which ends the flow and then delegates
   *here*. So this handler renders the screen either way; what a live flow changes is that it died on
   the way in.
7. **Anything else sent while idle** → `resend_view`: an unknown command (a bare `/` included), stray
   text or a non-text message re-sends the live view below it, or Home when none is known.
8. **`add_error_handler(on_error)`** — the last-resort net.

Every UI handler — all but the gate and the alert buttons — is registered wrapped in
`_holding_chat`, which holds the chat's `ChatLive.lock` for the handler's whole run: the lock a
stream repaint of the live message takes ([event-rendering.md](event-rendering.md), D142). A delegate
a handler calls is not wrapped again, since `asyncio.Lock` is not reentrant.

## The merged create + rename conversation

There is **one** `ConversationHandler` (`name="rename_create"`), carrying both workflow states:

- `AWAITING_REPO` — the create flow: the typed fuzzy search plus the `^rok:` / `^rbk:` / `^r:`
  picker callbacks.
- `AWAITING_NAME` — the rename capture: the typed new name, the `^renclr:` Clear, and the `^e:`
  « Back that cancels back to the env detail.

Folding them into one handler is what makes a mid-rename `Create` tap ordinary: with
`allow_reentry=True` PTB checks the **entry points before the current state's handlers**, so
`^Create$` claims the tap, ends the rename and enters `AWAITING_REPO`. `create_entry` drops the
rename stash on the way in. No cross-conversation state poke, no module global, no ordering
constraint between two handlers.

The entry points are the `m:create` tap, the `Create` action-bar label, and the `ren:` Rename tap.

### Leaving a live flow

The fallbacks are shared by both states and ordered narrow-to-wide, because PTB takes the first that
matches:

1. `_OPERATOR_TYPED & Regex("^(Envs|Home)$")` → `action_hub_abandon` — drops the stashes, runs the
   hub action, ends the conversation. No "are you sure".
2. `UpdateType.MESSAGE & COMMAND` → `workflow_command` — `/start` ends the flow and lands on Home.
   Any other command, a bare `/` included, names no screen: it re-sends the live view below it, as
   from idle, and the flow keeps waiting.
3. A pattern-less `CallbackQueryHandler` → `workflow_abandon_callback` — any button the live state
   and the entry points did not claim ends the flow and then renders what it names, through
   `on_callback`.
4. `UpdateType.MESSAGE` → `resend_view` — every message the routes above declined: one carrying no
   text, a forward. It re-sends the live view below it, and the flow keeps waiting.

These are the class form of the rule in [../ux/navigation.md](../ux/navigation.md): a door elsewhere
ends the live flow and still does what it says, and what names no screen ends nothing. **Dispatching
`/start` and the tap here, rather than falling through, is what makes the first half work** — a
conversation ends only by consuming the update, and a consumed update never reaches the handlers
registered after it. Every path that ends the flow forgets what it held through the single
`_drop_workflow_stashes`.

The entry points are the one door no fallback can cover: `allow_reentry=True` has PTB check them
first, so a `Rename` tap during a live create fires `rename_entry` and no fallback runs. The rule
still binds them — `rename_entry` drops the create's candidate stash on the way in, the mirror of
`create_entry` dropping the rename's.

### The message filters

Every route that reads a typed line off the operator carries `_OPERATOR_TYPED`
(`UpdateType.MESSAGE & ~FORWARDED`) — a fresh message composed in this chat, which is the only shape
that is the operator entering an answer and pressing send. That is both states' captures and the
hub-label fallback. On top of it the two captures exclude commands and the three action-bar labels
(`TEXT & ~COMMAND & ~Regex("^(Create|Envs|Home)$")`), so a tap is never swallowed as a repo query or
captured as a display name. Every other message route carries `UpdateType.MESSAGE`, which a forward
passes and an edit does not: the `Create` entry point, where a forwarded `Create` re-enters the
create just as its press does, `/start`, the idle routes and the two message fallbacks. No route
matches an edit, so an edited message is ignored, mid-flow and idle alike.

`per_message=False` is correct for a conversation mixing message and callback handlers; PTB's warning
about it is suppressed inside a `warnings.catch_warnings()` block at registration.

## The callback dispatcher

`on_callback` acks the query first (see below), partitions `query.data` into `(verb, arg)` and hands
both to `_dispatch_callback` — a flat `if verb == render.CB_*` ladder. Adding an action means adding
a `CB_*` constant, one branch, and a render function; do not grow a second router. The addressing the
`arg` carries is in [callback-data.md](callback-data.md).

Four shapes recur in that ladder and are worth naming, because a new verb should pick one:

- **Confirm-only verbs** (`stop`, `kill`, `del`, `rst`, `rt`, `sess`, `tmdel`) make no lifecycle
  call. The env-level ones GET the env purely to resolve its display label for the dialog copy; the
  session and timer ones resolve their item from the stash their row ref names instead.
- **Lifecycle verbs** (`stopok`, `killok`, `start`, `rstok`, `rtok`) call the controller, which
  returns the updated `Environment`, then render the detail from it onto the tapped message. Restart
  needs no shape of its own: it answers `202` + the env like the rest.
- **Op → render verbs** (`tnl`, the session stop) exist because the operation's own result is not an
  `Environment`: they call the op, then GET or re-render, then render. A confirmed session stop
  re-renders **the screen the row came from** — the Sessions list, or the Headless screen for an
  `h`-prefixed ref — since the stop removes the session and its detail is not a screen that can come
  back. It re-lists nothing: the screen renders off the set the stream last pushed, and the stopped
  session leaves it when the next `sessions` frame arrives. A confirmed timer delete (`tmdlok`) is
  the same shape, landing on the Timers list the timer leaves with its `timer-gone`. Run now
  (`tmrun`) calls and renders nothing: the run's own `timer` frames re-render the detail
  ([timers.md](timers.md)).
- **Render-only verbs** (`sesd`, the session detail; `cld`, a client's detail) call the controller
  not at all: the item is the row the screen that opened it already stashed, resolved through the row
  ref — which is also what says *which* of the two session screens' stashes it indexes. Surface ①'s
  per-session GET returns a `StatusSnapshot`, which carries no `state` — the field this screen leads
  with — and a `SessionView` only ever arrives as a list element; re-listing to render one screen
  would pick up a membership change and shift the rows the ref addresses. `/clients` has no per-client GET at all,
  so its detail could only be re-derived from a fresh list, which is the same hazard. `tmd`, a
  timer's detail, renders the timer the bot holds off the stream the same way, and calls the
  controller only to list environments for its labels.

## Ack, refuse, and the last-resort net

- **`_ack(query)`** answers a callback query to dismiss the client-side spinner, and swallows any
  failure. Answering is deliberately not load-bearing: a query that outlived a bot restart, an
  already-answered one, or a transport slip must not abort the render the operator is waiting for.
  The owning handler acks **exactly once** — a delegated restart re-entering `create_entry` passes
  `already_answered=True`, because Telegram invalidates a query on the first answer and a second
  would raise.
- **`_refuse`** sets a controller refusal as a banner over the view the operator acted from, its
  buttons kept, rather than as a message of its own. The handlers that call the controller —
  `on_callback`, `action_hub`, `resend_view` and the create and rename flows among them — catch
  `ControllerError` and hand it there, which is what makes a controller outage operator-visible
  rather than a pod-log traceback. Where the banner lands and what it says are in
  [../ux/refusals.md](../ux/refusals.md).
- **`on_error`** is registered with `add_error_handler` and catches whatever the typed handlers
  missed. It sets a generic `Something went wrong` banner the same way — holding the chat's lock as
  a UI handler does, or onto the tapped alert for an alert's button — and swallows a failure writing
  *that* so PTB's error machinery cannot loop back into it.

## Where each entry point sends the operator

The `Envs` label and `m:ls` both reach `_show_env_list` for the active list, and the list's
**Stopped** button (`m:stopped`) reaches it for the other one; the hub's `m:cap` reaches
`_show_capacity`, its `Clients` button `_show_clients` and its `m:tmr` `_show_timers`. The action bar
and the hub are not two implementations — every route lands in the same function, which is why the
surfaces can never drift apart. The `cl` verb serves the hub's tap, the clients screen's
Refresh and every « Back into it alike.

`_show_capacity` additionally lists environments, because a `CapacityEnvironment` carries no name and
the view needs an `env_id → label` map.

`_show_home` is the one hub action that cannot refuse: it renders a fixed screen and calls no
controller, so `action_hub`'s `except ControllerError` covers the `Envs` half alone. `_show_timers`
cannot refuse either: it renders the timers the bot holds.
