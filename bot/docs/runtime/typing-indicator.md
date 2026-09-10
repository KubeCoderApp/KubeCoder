# The typing indicator (D174)

A repo search takes ~15 s and a session start takes a moment; with no sign the bot is working, the
operator reads the silence as a failure. `with_typing` (`typing_indicator.py`) raises Telegram's
*typing…* chat action — but only once an action has been running long enough to be worth signalling.

## Two Bot API facts dictate the whole shape

Quoted verbatim in PTB's own `Bot.send_chat_action` docstring: the status "is set for **5 seconds or
less** (**when a message arrives from your bot, Telegram clients clear its typing status**)", and it
is recommended "only when a response from the bot will take a **noticeable** amount of time".

Three consequences:

- **It expires**, so one send covers only the first third of a long call. Hence the re-issue ticker
  at `TYPING_INTERVAL_SECONDS` (4 s), just inside the ~5 s window.
- **There is no way to take it down early.** Only expiry or a *message* from the bot clears it — and
  most flows answer by **editing** the tapped card, which is not a message arrival.
- **A message from the bot clears it.** The typed-input flows fresh-send their placeholder
  ([../ux/typed-input.md](../ux/typed-input.md)) *before* the controller call, so an action raised
  ahead of that placeholder would be wiped by it within ~100 ms.

## Hence the start delay

Nothing is sent until the action has already run for `TYPING_START_DELAY_SECONDS` (0.75 s). A fast
action finishes first and raises **no indicator at all**. That is Telegram's own "noticeable amount
of time" guidance made concrete, and it settles all three consequences at once: a 200 ms tap strands
nothing in the header for the rest of the ~5 s window; the placeholder has long since gone out before
the first action is sent; and a tap's `answerCallbackQuery`, which dismisses the button spinner, is
never held behind a chat-action round-trip.

Structurally, `_indicate` puts every one of its actions **after** a suspension point, so "a fast
action sends nothing" is a property of the shape rather than a threshold check.

## The seam is the handler entry point

`_controller(context)` returns a client holding neither the `Bot` nor a `chat_id`, so the individual
controller calls cannot be wrapped from inside it. Every function PTB routes an update to has both in
hand and is the natural unit of "one operator action" — so the decorator goes there. One indicator per
action however many controller calls sit behind it, and a call added later behind an existing entry
point inherits it with no new wrap. `on_callback` alone covers the entire `_dispatch_callback` verb
table.

**Decorated:** `create_entry`, `search_repos`, `pick_repo`, `confirm_create`, `confirm_back`,
`rename_entry`, `rename_capture`, `rename_clear`, `rename_cancel`, `cmd_ls`, `cmd_capacity`,
`action_hub` (which `action_hub_abandon` delegates to), and `on_callback`.

**Deliberately not:** `show_intro`, `idle_text`, `auth_gate`, `on_error` — none of them reaches the
controller, so there is nothing to wait for. Nor the three `workflow_abandon_*` fallbacks: each either
delegates straight to a handler that carries its own wrap (a `_COMMANDS` target, `on_callback`) or
makes no controller call at all. Nor `events.py`: it is driven by the
fleet subscription, not by an operator action, so nobody is waiting on it.

## Re-entrancy, and the flag you must not trust to be scoped

Several entry points delegate to each other (`pick_repo` and `confirm_back` → `create_entry`,
`action_hub_abandon` → `action_hub`), so a nested wrap must not stack a second ticker. `_ACTIVE`, set
by the outermost wrap, makes the inner call pass straight through.

`_ACTIVE` is a `ContextVar`, **but it carries no per-update scope.** With `concurrent_updates` unset —
the configuration this bot keeps — PTB awaits every update inline in one long-lived update-fetcher
task, so all updates share a single `contextvars.Context`. Per-update isolation is what the *rejected*
concurrent configuration would have bought. It is effectively a process-lifetime flag, narrowed to one
action solely by the wrapper's `finally`.

That makes a wedged flag the failure mode to design against: it is silent, it disables the indicator
for every later action for the life of the pod, and it logs nothing. So the release is **structural,
not conventional** — the `set()` and its reset bracket everything in one `try`/`finally`, the ticker's
creation included, and the region between the `set()` and the `try` holds **zero statements**
(`ticker` is pre-bound *above* the `set()` to keep it that way). The hazard there is **raising, not
awaiting**: a plain `Exception` from a non-awaiting statement would wedge it just as surely as a
`BaseException` from an awaited one, which is why the rule is "that region stays empty" rather than
"nothing may be awaited in it". Two tests pin the release, one per exception class, and both assert
that a *subsequent* action still gets an indicator.

## Posture and lifetime

**Best-effort, never load-bearing** — the same posture as the callback-query ack. A `sendChatAction`
failure is swallowed and logged at debug, because a cosmetic animation must never abort the action the
operator asked for. The ticker is plain `asyncio` rather than a PTB job because the `JobQueue` is
disabled, and it is cancelled **and reaped** in a `finally`, so it cannot outlive its call on any path.

**`concurrent_updates` stays unset** and is not needed here: the long call is `await`ed inside the
handler, so the loop is free and the ticker runs. Enabling it would change the ordering that the
conversation state and the `chat_data` stashes rely on.

## What the suite can and cannot prove

Both Telegram behaviours this rests on — the ~5 s expiry and the message-arrival clearing rule — are
*client* behaviour the in-process transport cannot exercise. The tests pin what the bot sends and
when (`.of("sendChatAction")`, with the two module constants shortened rather than sleeping for real
seconds — see [../test-harness.md](../test-harness.md)). The delay and the cadence as the operator
experiences them are a hand-verified live check on deploy.
