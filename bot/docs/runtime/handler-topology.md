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
3. **The commands** `/start`, `/help` (both → `show_intro`), `/ls`, `/capacity`, `/clients`.
4. **The idle action-bar hub taps** — `MessageHandler(Regex("^(Envs|Home)$"))` → `action_hub`,
   registered *before* the idle-text catch-all so a label routes to its hub action instead of
   re-dumping the intro. `Create` from idle is claimed by the conversation's entry point instead.
5. **The catch-all `CallbackQueryHandler(on_callback)`** — every per-env button and the remaining
   menu taps. The conversation owns `m:create`, `r:`, `rok:`, `rbk:`, `ren:`, `renclr:` and (in
   `AWAITING_NAME`) `e:`, so those never reach here.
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
the `ren:` Rename tap. The fallbacks are shared by both states: `/start` and `/help` (and the
`m:help` « Back) run `workflow_cancel`, which drops **both** workflow stashes and re-shows the intro;
`Regex("^(Envs|Home)$")` runs `action_hub_abandon`, which drops both stashes, runs the hub action
and ends the conversation — no "are you sure".

Both typed-text handlers exclude the three action-bar labels from their filter
(`TEXT & ~COMMAND & ~Regex("^(Create|Envs|Home)$")`), so a tap is never swallowed as a repo query
or captured as a display name. `per_message=False` is correct for a conversation mixing message and
callback handlers; PTB's warning about it is suppressed inside a `warnings.catch_warnings()` block at
registration.

## The callback dispatcher

`on_callback` acks the query first (see below), partitions `query.data` into `(verb, arg)` and hands
both to `_dispatch_callback` — a flat `if verb == render.CB_*` ladder. Adding an action means adding
a `CB_*` constant, one branch, and a render function; do not grow a second router. The addressing the
`arg` carries is in [callback-data.md](callback-data.md).

Five shapes recur in that ladder and are worth naming, because a new verb should pick one:

- **Confirm-only verbs** (`stop`, `kill`, `del`, `rst`, `rt`, `sess`) make no lifecycle call.
  The env-level ones GET the env purely to resolve its display label for the dialog copy; the session
  one resolves the name from the stash its row ref names instead.
- **Lifecycle verbs** (`stopok`, `killok`, `start`, `rstok`, `rtok`) call the controller, which
  returns the updated `Environment`, then track the message and render the detail into it. Restart
  needs no shape of its own: it answers `202` + the env like the rest.
- **Op → render verbs** (`tnl`, the session stop) exist because the operation's own result is not an
  `Environment`: they call the op, then GET or re-render, then render. A confirmed session stop
  re-renders **the screen the row came from** — the Sessions list, or the Headless screen for an
  `h`-prefixed ref — since the stop removes the session and its detail is not a screen that can come
  back. It re-lists nothing: the screen renders off the set the stream last pushed, and the stopped
  session leaves it when the next `sessions` frame arrives.
- **Render-only verbs** (`sesd`, the session detail; `cld`, a client's detail) call the controller
  not at all: the item is the row the screen that opened it already stashed, resolved through the row
  ref — which is also what says *which* of the two session screens' stashes it indexes. Surface ①'s
  per-session GET returns a `StatusSnapshot`, which carries no `state` — the field this screen leads
  with — and a `SessionView` only ever arrives as a list element; re-listing to render one screen
  would pick up a membership change and shift the rows the ref addresses. `/clients` has no per-client GET at all,
  so its detail could only be re-derived from a fresh list, which is the same hazard.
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

`/ls`, the `Envs` label and `m:ls` all reach `_show_env_list`; `/capacity` and the hub's `m:cap` both
reach `_show_capacity`; `/clients` and the hub's `Clients` button both reach `_show_clients`. Neither
the action bar nor the hub is a second implementation of the commands — every route lands in the same
function, which is why the surfaces can never drift apart. The `cl` verb serves the hub's tap, the
clients screen's Refresh and every « Back into it alike.

`_show_capacity` additionally lists environments, because a `CapacityEnvironment` carries no name and
the view needs an `env_id → label` map.

`_show_home` is the one hub action that cannot refuse: it renders a fixed screen and calls no
controller, so `action_hub`'s `except ControllerError` covers the `Envs` half alone.
