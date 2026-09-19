# The PTB handler topology

Which handler claims which inbound update. `register_handlers(application)` (`handlers.py`) wires
the whole thing in one function, and **registration order is load-bearing** — PTB runs groups
lowest-first and, within a group, tries handlers in registration order.

## The order, as registered

1. **The auth gate**, group `-1`: a `TypeHandler(Update, auth_gate)` that runs before every other
   handler. It admits an update only from a **private** chat whose id is in
   `settings.allowed_chat_ids`, and raises `ApplicationHandlerStop` for everything else — so an
   unauthorised update produces no outbound Telegram or controller call at all. DM-only; group chats
   never pass.
2. **The merged create + rename `ConversationHandler`** (below).
3. **The commands** `/start`, `/help` (both → `show_intro`), `/ls`, `/capacity`, `/clients` — one
   `CommandHandler` each, registered by iterating the `_COMMANDS` table that the conversation's
   command fallback also dispatches off, so a command cannot gain an idle route without also gaining
   its mid-flow one. `/create` is absent: it is a conversation entry point.
4. **The idle action-bar hub taps** — `MessageHandler(Regex("^(Envs|Home)$"))` → `action_hub`,
   registered *before* the idle-text catch-all so a label routes to its hub action instead of
   re-dumping the intro. `Create` from idle is claimed by the conversation's entry point instead.
5. **The catch-all `CallbackQueryHandler(on_callback)`** — every per-env button and the remaining
   menu taps. A **live** conversation claims every callback query before this one: its own verbs
   (`m:create`, `r:`, `rok:`, `rbk:`, `ren:`, `renclr:`, and `e:` in `AWAITING_NAME`) by pattern, and
   everything else through the pattern-less fallback below — which ends the flow and then delegates
   *here*. So this handler renders the screen either way; what a live flow changes is that it died on
   the way in.
6. **Idle text** (`TEXT & ~COMMAND`) and **unknown commands** (`COMMAND`), both re-showing the intro.
7. **`add_error_handler(on_error)`** — the last-resort net.

## The merged create + rename conversation

There is **one** `ConversationHandler` (`name="rename_create"`), carrying both workflow states:

- `AWAITING_REPO` — the `/create` flow: the typed fuzzy search plus the `^rok:` / `^rbk:` / `^r:`
  picker callbacks.
- `AWAITING_NAME` — the rename capture: the typed new name, the `^renclr:` Clear, and the `^e:`
  « Back that cancels back to the env detail.

Folding them into one handler is what makes a mid-rename `Create` tap ordinary: with
`allow_reentry=True` PTB checks the **entry points before the current state's handlers**, so
`^Create$` claims the tap, ends the rename and enters `AWAITING_REPO`. `create_entry` drops the
rename stash on the way in. No cross-conversation state poke, no module global, no ordering
constraint between two handlers.

The entry points are the `/create` command, the `m:create` tap, the `Create` action-bar label, and
the `ren:` Rename tap.

### Leaving a live flow

The fallbacks are shared by both states and ordered narrow-to-wide, because PTB takes the first that
matches:

1. `_OPERATOR_TYPED & Regex("^(Envs|Home)$")` → `action_hub_abandon` — drops the stashes, runs the
   hub action, ends the conversation. No "are you sure".
2. `filters.COMMAND` → `workflow_abandon_command` — any command ends the flow and then runs, off the
   same `_COMMANDS` table the idle routes use. An unknown command, a bare `/` included, re-shows the
   intro exactly as it does from idle.
3. A pattern-less `CallbackQueryHandler` → `workflow_abandon_callback` — any button the live state
   and the entry points did not claim ends the flow and then renders what it names, through
   `on_callback`.
4. `filters.ALL` → `workflow_abandon_message` — every message shape the routes above declined: one
   carrying no text, an in-place edit, a forward. `filters.ALL` only ever sees a message-ish update,
   so it claims nothing 3 owns. None of these names a screen the way a command or a button does, so
   the cancellation notice is the whole of what it renders.

The last three are the class form of the rule in [../ux/navigation.md](../ux/navigation.md):
anything that is not the live flow's own next step ends it and still does what it says. **Dispatching
the command and the tap here, rather than falling through, is what makes that work** — a conversation
ends only by consuming the update, and a consumed update never reaches the handlers registered after
it. Every one of these paths forgets what the flow held through the single `_drop_workflow_stashes`.

The entry points are the one door no fallback can cover: `allow_reentry=True` has PTB check them
first, so a `Rename` tap during a live create fires `rename_entry` and no fallback runs. The rule
still binds them — `rename_entry` drops the create's candidate stash on the way in, the mirror of
`create_entry` dropping the rename's.

The interleaving half of that rule rides one `chat_data` flag,
`stash.WORKFLOW_INTERRUPTED`. `EventRenderer` raises it on every **fresh** send and on no edit
([event-rendering.md](event-rendering.md)); two wrappers here read it. `_flow_step(flow)` guards the
six steps the live states act through — `search_repos`, `pick_repo`, `confirm_create`, `confirm_back`,
`rename_capture`, `rename_clear`, with `rename_cancel` the deliberate exception
([../ux/navigation.md](../ux/navigation.md)): a raised flag means the step does not act — the stashes
go, a fresh-sent `render.workflow_interrupted(flow)` says so, and the conversation ENDs.
`_opens_flow_window` clears the flag on every return into `AWAITING_REPO`/`AWAITING_NAME`, so the
window is measured from the flow's last render rather than from its start, and a flag left standing by
a flow that already ENDed can never refuse the next one. Checking where the flow next acts, rather
than hooking every outbound send, is what keeps the rule inside the conversation.

### The message filters

Every route that reads a typed line off the operator carries `_OPERATOR_TYPED`
(`UpdateType.MESSAGE & ~FORWARDED`) — a fresh message composed in this chat, which is the only shape
that is the operator entering an answer and pressing send. That is both states' captures and the
hub-label fallback. On top of it the two captures exclude commands and the three action-bar labels
(`TEXT & ~COMMAND & ~Regex("^(Create|Envs|Home)$")`), so a tap is never swallowed as a repo query or
captured as a display name. Three message routes stay deliberately wide: the two create entry points,
where an edited or forwarded `Create` re-enters the create just as its tap does, and the command
fallback, which reads `effective_message` and so ends the flow and runs the command even when the
command was an edit.

`per_message=False` is correct for a conversation mixing message and callback handlers; PTB's warning
about it is suppressed inside a `warnings.catch_warnings()` block at registration.

## The callback dispatcher

`on_callback` acks the query first (see below), partitions `query.data` into `(verb, arg)` and hands
both to `_dispatch_callback` — a flat `if verb == render.CB_*` ladder. Adding an action means adding
a `CB_*` constant, one branch, and a render function; do not grow a second router. The addressing the
`arg` carries is in [callback-data.md](callback-data.md).

Five shapes recur in that ladder and are worth naming, because a new verb should pick one:

- **Confirm-only verbs** (`stop`, `kill`, `del`, `rst`, `rt`, `sess`, `tmdel`) make no lifecycle
  call. The env-level ones GET the env purely to resolve its display label for the dialog copy; the
  session and timer ones resolve their item from the stash their row ref names instead.
- **Lifecycle verbs** (`stopok`, `killok`, `start`, `rstok`, `rtok`) call the controller, which
  returns the updated `Environment`, then track the message and render the detail into it. Restart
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
- **Answer-a-prompt verbs** (`enrok` / `enrno`, the enrollment approve and deny) call the controller
  and edit the tapped message into a **button-less terminal** in place. They render no screen the
  operator can come back to, because the thing they acted on is settled: the message the operator
  tapped is what says which request resolved. A request the controller no longer holds pending is a
  terminal outcome of the flow rather than a refusal — the client reports it as `False` and the
  prompt closes ([controller-client.md](controller-client.md)).

## Ack, refuse, and the last-resort net

- **`_ack(query)`** answers a callback query to dismiss the client-side spinner, and swallows any
  failure. Answering is deliberately not load-bearing: a query that outlived a bot restart, an
  already-answered one, or a transport slip must not abort the render the operator is waiting for.
  The owning handler acks **exactly once** — a delegated restart re-entering `create_entry` passes
  `already_answered=True`, because Telegram invalidates a query on the first answer and a second
  would raise.
- **`_refuse`** posts a controller refusal as a **fresh** message so the menu or detail it came from
  stays put. `on_callback`, `cmd_ls`, `cmd_capacity`, `cmd_clients` and `action_hub` each wrap their
  work in `except ControllerError → _refuse`, which is what makes a controller outage
  operator-visible rather than a pod-log traceback. What the message says is in
  [../ux/refusals.md](../ux/refusals.md).
- **`on_error`** is registered with `add_error_handler` and catches whatever the typed handlers
  missed. It posts a generic "something went wrong" to the effective chat, and swallows a failure
  posting *that* so PTB's error machinery cannot loop back into it.

## Where each entry point sends the operator

`/ls`, the `Envs` label and `m:ls` all reach `_show_env_list` for the active list, and the list's
**Stopped** button (`m:stopped`) reaches it for the other one; `/capacity` and the hub's `m:cap`
both reach `_show_capacity`; `/clients` and the hub's `Clients` button both reach `_show_clients`;
the hub's `m:tmr` reaches `_show_timers`, which has no typed command. Neither the action bar nor the
hub is a second implementation of the commands — every route lands in the same function, which is
why the surfaces can never drift apart. The `cl` verb serves the hub's tap, the clients screen's
Refresh and every « Back into it alike.

`_show_capacity` additionally lists environments, because a `CapacityEnvironment` carries no name and
the view needs an `env_id → label` map.

`_show_home` is the one hub action that cannot refuse: it renders a fixed screen and calls no
controller, so `action_hub`'s `except ControllerError` covers the `Envs` half alone. It releases every
claim on the message it lands on first ([event-rendering.md](event-rendering.md)). `_show_timers`
cannot refuse either: it renders the timers the bot holds.
