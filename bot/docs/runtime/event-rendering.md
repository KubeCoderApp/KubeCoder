# Rendering the controller's pushed state

`EventRenderer` (`events.py`) turns one frame off the [fleet subscription](fleet-subscription.md)
into a Telegram message. It is **not** a PTB handler — it has seven entry points, one per frame
kind: `handle_state`, `handle_gone`, `handle_sessions`, `handle_notification`, `handle_enrollment`,
`handle_timer` and `handle_timer_gone` — plus `seed`, the one entry point no frame drives (below).
`handle_state`, `handle_gone` and `handle_notification` are the card path, and everything below
about tracking and the list refresh is theirs. `handle_sessions` is env-keyed too but reaches none
of it — it edits the messages holding one of that env's session screens and touches neither the
fleet nor the env list. `handle_enrollment` names no env at all and only ever broadcasts. The two
timer entry points name no env either: they fold the timer channel into the held timers, re-render
the Timers screens and broadcast an observed skip, failure or forced stop ([timers.md](timers.md)).
What a frame *means* is decided upstream of the rendering, by the fleet the renderer holds
([fleet-view.md](fleet-view.md)); this doc is what happens to the message.

## Edit the tracked message, or broadcast fresh

`_render_frame` asks `BotState.messages_for(env_id)` which messages render this env:

- **Something is tracked** → edit each of them in place, each card's `« Back` returning to the env
  list that card holds (below), **skipping any message that holds one of the env's session
  screens**. A failure is logged per message and does not abort the rest; the
  message may simply be gone.
- **Nothing is tracked and the frame is broadcastable** → post a fresh message to **every**
  allow-listed chat and track the resulting id, so later frames for that env edit instead. This is
  how an env created out-of-band, or seen after a restart, attaches itself. A broadcast card came
  from no list, so its `« Back` returns to the active one.

A skipped message stays **tracked**, so the card lands there again the moment the screen backs out —
and so a claimed message never counts as "nothing is tracked" and never earns a second card beside
the first.

A `gone` frame is the one non-broadcast case: it renders the terminal line only into messages that
already exist, then untracks the env. There is no point announcing the deletion of an env the chat
never saw. The frame carries the env-id and nothing else, so the label and the repo come from the env
the bot holds — read **before** `FleetView.forget` drops it.

Failures are isolated per chat throughout — one chat that the bot can no longer write to must never
block delivery to the others.

The same distinction decides whether a live create or rename survives the frame. **Every fresh send
this module makes raises the flag the interleaving rule reads** — the card broadcast, the six
standalone broadcasts below, and the notification's degraded re-send among them — and **no edit
does**. A card edited in place leaves the flow's prompt exactly where it was, while a fresh message
moves it off the bottom of the chat; every env state transition edits its tracked card, so counting
those would cancel a rename on background churn. What the flag does when the flow next acts is
[../ux/navigation.md](../ux/navigation.md).

## Ordering is the subscription's, not this module's (D142)

Frames arrive on one connection and are dispatched one at a time in arrival order, so nothing here
serializes per env and nothing compares timestamps: `stopping` → `stopped` folds into the held fleet
in that order because it arrived in that order, and a state frame is idempotent, so a redelivered one
folds to the same state. The concurrency that remains is a Telegram handler writing a UI chat's live
message beside the stream's repaint of it, each on a task of its own, and the chat's lock
(`ChatLive.lock`, one per UI chat) covers it. A handler holds it for its whole run, so the controller
read it renders from is inside it; a repaint holds it across resolving the live view and writing it.
Whichever writer goes second resolved later, so its write is the one that lands last. A repaint runs
deferred, on its chat's own task, so it never holds up the dispatch of later frames, another chat's
repaint or an alert.

## The env list refreshes itself, under its own lock

Every rendered change also re-renders the env list each chat is showing, as the list it shows,
active or Stopped ([../ux/navigation.md](../ux/navigation.md)). The connect-time seed (below) does
too. That is what makes each list follow statuses and membership rather than freezing at the moment
it was asked for, and what moves an env that stops or starts from one list to the other.
It reads the fleet the bot already holds, so there is no controller round-trip on the change path and
no failure arm — the read cannot fail. It is also why a refreshed list names no withheld env
([../ux/button-rows.md](../ux/button-rows.md)): what the bot holds is envs and no second class — a
withheld env it was already holding keeps its row there ([fleet-view.md](fleet-view.md)) — so the
refresh has nothing withheld to name. That line belongs to the handler's own render, the one that
resolves its fleet by fetching.

**The lock spans resolve *and* write, for every writer of a list message** — this refresh and the
handler's own `_show_env_list` alike. The handler resolves its fleet by *fetching*, so two writers
that each resolved their own fleet could otherwise land in either order, and the older one landing
last would leave the list behind. Holding `BotState.list_lock` across the pair makes the last write
the one that resolved last.

The "is a list on screen?" test is **inside** the lock with the resolve and the edits. A render tracks
its message only after both of its awaits, so a chat can be unclaimed while a render is in flight; a
refresh that tested outside would find no claim there, take none, and leave that render's older fleet
standing with nothing scheduled to correct it. Waiting for the lock puts the refresh after it, on a
later fleet.

A `sessions`, `notification`, `enrollment`, `timer` or `timer-gone` frame takes no list refresh —
none of them changes any env state, and nothing on the card or the list carries a session set or a
timer. Per-chat
edit failures are isolated the way the card path's are, and re-rendering identical content is already
a benign no-op ([message-path.md](message-path.md)), so a frame that changes nothing visible needs no diffing guard.

`BotState` holds **four** tracking dimensions and enforces **one message renders one view** across
them, on the message id. Env tracking is keyed by env and chat, and holds beside the message the env
list that card's `« Back` returns to (`card_origin`). List tracking is keyed by **chat**, since a
list message has no single `env_id`, and holds which of the two lists the message shows.
Session-screen tracking is keyed by `(chat_id, message_id)`, since a screen is an edit into the
env's own tracked message and it is the *message* that is showing something other than the card;
Timers-screen tracking by `(chat_id, message_id)` too, since a Timers screen belongs to no env
([timers.md](timers.md)). Claiming a message for an env, for the list or for a Timers screen
releases every other claim on it, which is what covers the routes that rewrite a message into
something else — tapping an env row (`_show_env` → `track_message`), the list's Create control,
which releases explicitly before the picker edit lands, and every screen backing out to the card.
**Home** is the one view nothing re-renders, so landing on it drops every claim on its message
(`release_message`): a claim left standing would edit its own view back over the hub on the next
frame. All four maps are as disposable as the rest of `BotState`: a restart drops them and the next
**Envs** re-establishes the list, which nothing re-broadcasts on its own.

**A card's origin rides its claim.** `es:` claims the message with the Stopped list as its origin.
A claim that names no origin (`e:`, an action, a create) keeps the origin the message already holds
as that env's card. That covers a screen or a confirm backing out onto the card and an action
re-rendering it. Any other message gets the active list. The typed rename's fresh card takes the
origin of the prompt it replaces, and a broadcast card takes the active list. The origin goes
whenever the claim does. So once the env's card is opened on another message, an older card left
behind in the chat re-renders with a `« Back` to the active list.

## The seed converges the screen onto the fleet it adopts

`seed` runs on every connect ([fleet-subscription.md](fleet-subscription.md)) and is the one entry
point no frame drives. Adopting the fetched fleet is not enough on a *re*connect: the changes it
adopts rode frames no subscriber was there to read, so each of them has a screen owed to it. So the
seed renders too. It first drops the held timers and re-renders every Timers screen onto the empty
set, since the stream re-seeds the timers frame by frame ([timers.md](timers.md)); then, in this
order — an env the fetch no longer holds goes through `handle_gone`,
**before** the fleet is replaced, because the deleted line's label and repo come from the env still
held; then every env the fetch **projected** re-renders its card; then every chat's list refreshes off
the adopted fleet.

The departure set subtracts the fetch's `unprojectable` class as well as its `items`
([fleet-view.md](fleet-view.md)): an env the controller could not project is absent from `items`
without having departed, and a departure taken here is terminal — the deleted line is the last word
that env's card ever gets. A retained env re-renders nothing either, for the same reason it was
retained: the fetch carries no newer state to render it from, so its card, its screens and its row
stand as they were. Without that a chat would keep a departed env's row, a status that moved while the
bot was away, and a tracked card for an env the fleet no longer holds, until an unrelated env
produced a frame.

All of it is **silent and edit-only**, which is what keeps the seed's own silence intact
([fleet-view.md](fleet-view.md)): nothing here is observed, so no card takes an arrival word and no
standalone message fires, and the card re-render passes `broadcast=False`, so an env with nothing
tracked renders nothing rather than attaching itself. The process's **first** connect therefore
renders nothing at all — nothing is tracked and no chat is showing a list.

The re-render is unconditional over the whole adopted fleet rather than change-aware: no diffing, and
no "is this env tracked?" test in front of it. `_render_frame` already no-ops when nothing is tracked
and already skips a message holding a session screen, and Telegram answers an identical edit `message
is not modified`, which `send_or_edit` swallows ([message-path.md](message-path.md)).

## The pushed session set re-renders the screens showing it

`handle_sessions` adopts the env's whole set into the in-memory `SessionSets` (`sessions.py`, one
store shared with the handler layer), then re-renders every message the state above records as
showing one of that env's session screens — a Sessions list from the set's interactive half, a
Headless screen from its headless half. A session that appeared, ended or was retitled reaches the
operator with no press, and so does the `Headless (n)` count the list carries.

**The re-render re-stashes in the same act**, because a row addresses its session by index into the
list on screen: leaving the old stash standing would let a tap resolve a row the operator never saw
(D146, [callback-data.md](callback-data.md)). The stash slot is scoped to the message, so the
re-stash reaches only the message it re-rendered.

**The `frozen` screens are deliberately left alone** — the session detail, its stop confirm and the
launch-folder picker each render from what a list stashed, so moving one under the operator is
exactly the hazard the stash exists to close.

A `gone` frame releases the env's screen claims **before** its own render, so the departure line
lands on a dead session screen like on any of the env's other messages, and drops the env's held set.

## Notification loudness (D107)

Loudness splits by **chat role**. Every alert is **loud**: it goes to the alerts chats because the
operator should see the thing now, and `messaging.send_alert` keeps `send_or_edit`'s default — the
tunnel device login a handler sends included. Nothing in a **UI chat** buzzes: a stream frame only
ever edits the live message there, and edits never notify, while every fresh send the UI makes —
the answer to the operator's own input, the keyboard carrier — is silent, since the operator is
already looking ([message-path.md](message-path.md)). In a chat in both lists, the alerts are loud
and the UI's sends silent.

## The six standalone broadcasts

All six are **fresh and untracked** on purpose — tracking one would re-point the env's later edits
at it and orphan the real detail card, and neither the enrollment prompt nor a timer message is an
env card at all. The last five share one send path (`_broadcast_fresh`), which is `send_or_edit`'s
fresh send with the same per-chat error isolation as the card broadcast and no degrade branch: a
bot-rendered message is already escaped and budgeted.

- **The agent notification** carries the agent's own text and is sent **verbatim** so the agent's
  Telegram HTML renders. On a Telegram `BadRequest` — malformed markup, or an over-length body — the
  message is re-sent HTML-escaped and clamped
  (`render.agent_notification_degraded`), so a broken ping arrives *degraded* rather than being lost.
  The degrade is per chat: a chat that accepted the verbatim send never sees the fallback, and a
  well-formed in-budget notification never reaches the escape path at all. Its display label comes
  from the env the bot holds — the frame carries only the env-id and the message.
- **The issues notification** fires on an observed arrival at `running` carrying a pending repo
  cleanup, once per arrival; the handler-driven `/start` response deliberately does not surface it.
  Its content and its single control are in [../ux/env-card.md](../ux/env-card.md).
- **The restart broadcast** fires on every restart the bot announces, alongside the card render that
  change already does. An involuntary restart is a *transient* fact: the card can only say that one
  happened and then keeps saying it until its next re-render, so the reason goes out as its own
  message, which is over once read. Every restart the bot announces reports a reason — that is the
  announcement gate itself ([fleet-view.md](fleet-view.md)). Its content and its single control are
  in [../ux/env-card.md](../ux/env-card.md).
- **The enrollment prompt** is the one broadcast that names no environment: a machine holding no
  credential asked to be enrolled, and this is the operator's approve/deny gate in front of the
  [mint](../../../controller/docs/architecture/client-enrollment.md). Everything it renders rides
  the frame, so answering needs no follow-up fetch, and the verification code on it is the point:
  the asking machine displays the same code, so comparing the two is what binds the credential to
  the machine in front of the operator. Its copy and the three terminals a
  tap edits it into are in [../ux/confirmations.md](../ux/confirmations.md). The controller
  re-announces every still-pending request on each connect, so a reconnect posts a **fresh** prompt
  for a request already on screen — by design, since every copy addresses the same request id and
  whichever is answered second is told the request is closed.
- **The timer skip / failure message** fires when a pushed timer carries a `lastFailure` the bot did
  not hold, and never for a timer first seen — a reconnect's seed included, the opposite of the
  enrollment prompt. It carries no control. The decision and the words are
  [timers.md](timers.md)'s.
- **The timer forced-stop message** fires when a pushed timer carries a `lastForcedStop` the bot
  did not hold whose stop ended a session besides the run's own, or could not list them — an
  environment on the timer's overflow lease, stopped at a run's end. It names the environment but
  is no env card, and carries no control. It follows the skip / failure message's first-sighting
  rule; the decision and the words are [timers.md](timers.md)'s.

## The header word

Every `state` frame renders the full env card from the `Environment` it carries, with one override:
the word `FleetView` derived from the change it observed. The icon is never overridden, and a change
that earned no word heads the card with the env's own status word. The map and the rest of the header
rule are in [../ux/status-formatting.md](../ux/status-formatting.md).

Only the word moves: the icon, the `status_reason` rider, the buttons and the issues section come from
the projection either way.
