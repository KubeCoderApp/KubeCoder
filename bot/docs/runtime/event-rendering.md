# Rendering the controller's pushed state

`EventRenderer` (`events.py`) is what a frame off the [fleet subscription](fleet-subscription.md)
does to Telegram. It is **not** a PTB handler — it has seven entry points, one per frame kind it renders:
`handle_state`, `handle_gone`, `handle_sessions`, `handle_notification`, `handle_enrollment`,
`handle_timer` and `handle_timer_gone` — plus `seed`, the one entry point no frame drives (below).

A frame does up to two things. It folds into the state the bot holds and **marks** what it changed,
and each UI chat's **repaint** turns the marks into an edit of that chat's live message
([live-message.md](live-message.md), D286). And it sends the **alerts** the change fires to the
alerts chats. Which alerts fire is decided upstream of this module: by the fleet the renderer holds
([fleet-view.md](fleet-view.md)) for an env, and by the held timers ([timers.md](timers.md)) for a
timer.

| Frame | Folds into | Marks | Alerts |
| --- | --- | --- | --- |
| `state` | the held fleet (`FleetView.observe`) | the env | a failure, a repo cleanup pending, a restart — as the observation says |
| `gone` | drops the env from the fleet and its session set | the env | none |
| `sessions` | the env's whole session set (`SessionSets.observe`) | the env's sessions | none |
| `notification` | nothing | nothing | the agent notification |
| `enrollment` | nothing | nothing | the enrollment prompt, once per request |
| `timer` | the held timers (`TimerSet.observe`) | the timer | a skip or failure, a forced stop |
| `timer-gone` | drops the timer, when held | the timer | none |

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

## The repaint: deferred per chat, at most once a second

`_mark(change)` hands a `Change(feed, subject)` — the fleet, an env's session set or the timers, and
the env or timer it moved — to **every** UI chat `BotState` holds, whatever the chat shows, and
schedules that chat's repaint where none is pending. Every chat is marked because a handler
mid-render has yet to record the view it is writing; only the repaint, under the chat's lock after
that handler, can test the change against it.

`_repaint` runs on a task of its own per chat, while any change is pending. It waits until
`REPAINT_INTERVAL_SECONDS` (1.0 s) have passed since the chat's last stream write, then, holding the
chat's lock, takes the pending changes, asks `_paint` what they make of the live view, edits the live
message and records the view it now shows. Each write renders what the bot holds when it is made, so
the latest frame wins and every change marked while the repaint waited collapses into that one edit.
A `sessions` frame arrives at every agent turn boundary, so the bound is what keeps a busy env's
Sessions list from being rewritten frame by frame.

A repaint **never sends**: it edits the live message or does nothing, and a chat with no live message
has nothing to repaint. A failed edit is logged and left for the next write to correct; a render that
raises is logged and the chat's repaints go on. `aclose()`, which `FleetSubscriber.stop` calls,
cancels every repaint still pending. What a handler's own write already shows is not repainted again
— the `shown` changes ([live-message.md](live-message.md)).

## What each live view follows

`_paint` decides from the live view alone:

| Live view | Repainted on | Backs out, once its subject is gone, to |
| --- | --- | --- |
| An env list | any env change, as the list it shows | — |
| An env's card | that env's change | the env list the card came from |
| An env's dialog — a lifecycle confirm, the rename prompt, the launch-folder picker | never | the env list the card came from |
| An env's Sessions list or Headless screen | that env's session-set change | the env list the card came from |
| A session's detail or stop confirm | never | the list its row came from, once the session leaves the set; the env list the card came from, once the env is gone |
| The Timers list | any timer change | — |
| A timer's detail | that timer's change | the Timers list |
| A timer's delete confirm | never | the Timers list |
| Home, Capacity, the clients screens, the create flow | never | — |

**A departure is an env change for an env the fleet no longer holds.** Every way an env leaves the
fleet is `handle_gone`, which marks it, so a repaint finding such a change backs any screen of that
env out to the list its card came from (`EnvView.origin`) — the same landing a Delete the controller
answers as already gone takes ([../ux/navigation.md](../ux/navigation.md), D273). The env list itself
follows statuses and membership the same way, so an env that stops or starts moves from one list to
the other by itself.

**A repainted list reads the fleet the bot holds**, so there is no controller round-trip on the
change path and no failure arm. It is also why a repainted list names no withheld env
([../ux/button-rows.md](../ux/button-rows.md)): what the bot holds is envs and no second class — a
withheld env it was already holding keeps its row there ([fleet-view.md](fleet-view.md)). That line
belongs to the handler's own render, the one that resolves its fleet by fetching.

**A repainted session or Timers list re-stashes in the same act**, because a row addresses its item
by index into the list on screen: leaving the old stash standing would let a tap resolve a row the
operator never saw (D146, [callback-data.md](callback-data.md)). The stash slot is scoped to the
message, so the re-stash reaches only the live message.

**The frozen screens are never repainted** — a session's detail and stop confirm, the launch-folder
picker and the lifecycle confirms either render from what a list stashed or ask a question, so moving
one under the operator is exactly the hazard the stash exists to close. They only back out. A Stop or
`Yes, stop` tapped on the live message once a back-out has replaced the session it showed acts on
nothing and lands on the list: the back-out re-stashed the slot the tap indexes (`_shows_session`).

**A session has left its set only where the bot can tell**, because a back-out nothing corrects is
worse than a screen the next tap corrects. Two guards decide it (`_session_left`):

- **The env's set must have arrived.** `SessionSets` answers an empty set for an env no frame has
  reached, so absence counts only once one has (`SessionSets.holds`): a session screen open across a
  bot restart does not back out before the stream's seed.
- **A headless session leaves only a live set.** For a stopped env, or a running one whose worker the
  controller cannot reach, the controller sends the set the env's next boot restores — interactive
  rows only ([controller-api.md](../../../docs/api/controller-api.md)). So a headless session's detail
  backs out only on a set that holds a headless row, or for an env whose worker-derived fields are
  present (`setup` set, or `setupRunning` true), which the controller fills from the same worker
  status the live set comes from.

## The seed converges the live messages onto the fleet it adopts

`seed` runs on every connect ([fleet-subscription.md](fleet-subscription.md)) and is the one entry
point no frame drives. Adopting the fetched fleet is not enough on a *re*connect: the changes it
adopts rode frames no subscriber was there to read, so each of them is marked like the frame it
replaces. In order: it drops the held timers and marks them, since the stream re-seeds the timers
frame by frame ([timers.md](timers.md)); an env the bot held that the fetch no longer holds goes
through `handle_gone`; the fleet is replaced; and every env the fetch **projected** is marked.

The departure set subtracts the fetch's `unprojectable` class as well as its `items`
([fleet-view.md](fleet-view.md)): an env the controller could not project is absent from `items`
without having departed, and a departure taken here is terminal. A retained env is not marked
either, for the same reason it was retained: the fetch carries no newer state to render it from, so
its screens stand as they were.

All of it is **silent and edit-only**, which keeps the seed's own silence
([fleet-view.md](fleet-view.md)): nothing here is observed, so no alert fires, and a repaint only ever
edits. The process's **first** connect therefore renders nothing at all — no chat has a live message
yet. The marking is unconditional over the adopted fleet rather than change-aware: no diffing, since
a repaint tests each change against the live view, and Telegram answers an identical edit `message
is not modified`, which `send_or_edit` swallows ([message-path.md](message-path.md)).

## Notification loudness (D107)

Loudness splits by **chat role**. Every alert is **loud**: it goes to the alerts chats because the
operator should see the thing now, and `messaging.send_alert` keeps `send_or_edit`'s default — the
tunnel device login a handler sends included. Nothing in a **UI chat** buzzes: a stream frame only
ever edits the live message there, and edits never notify, while every fresh send the UI makes —
the answer to the operator's own input, the keyboard carrier — is silent, since the operator is
already looking ([message-path.md](message-path.md)). In a chat in both lists, the alerts are loud
and the UI's sends silent.

## The alerts

Every alert goes out through `messaging.send_alert`: a fresh send to every alerts chat, loud, never
made anything's live message, and never sent to a chat that is a UI chat alone. One chat's failure is
logged and never blocks the rest, and the call returns how many chats it reached. In a chat in both
lists an alert lands below the live message and leaves it, and any flow waiting there, as it is
([../ux/navigation.md](../ux/navigation.md)). No alert carries a control that opens an env
([../conventions.md](../conventions.md), D285). There are eight kinds, seven of them sent here:

- **The failed alert, the restart alert and the repo-cleanup alert** — the three a `state` frame's
  observation fires. Their bodies are in [../ux/env-card.md](../ux/env-card.md); the cleanup alert's
  `Clean up` is answered in whichever chat the alert sits
  ([handler-topology.md](handler-topology.md)).
- **The agent notification** carries the agent's own text and is sent **verbatim** so the agent's
  Telegram HTML renders. A chat whose Telegram refuses it with a `BadRequest` — malformed markup, or
  an over-length body — is sent it HTML-escaped and clamped instead
  (`render.agent_notification_degraded`), so a broken ping arrives *degraded* rather than being lost.
  The degrade is per chat: a chat that accepted the verbatim send never sees the fallback, and a
  well-formed in-budget notification never reaches the escape path at all. Its display label comes
  from the env the bot holds — the frame carries only the env-id and the message.
- **The enrollment prompt** is the one alert that names no environment: a machine holding no
  credential asked to be enrolled, and this is the operator's approve/deny gate in front of the
  [mint](../../../controller/docs/architecture/client-enrollment.md). Everything it renders rides
  the frame, so answering needs no follow-up fetch, and the verification code on it is the point:
  the asking machine displays the same code, so comparing the two is what binds the credential to
  the machine in front of the operator. Its copy and the three terminals a tap edits it into are in
  [../ux/confirmations.md](../ux/confirmations.md). The controller re-announces every still-pending
  request on each connect, so the bot posts each request id **once** for the life of the process
  (`EventRenderer._announced`). An id counts as posted only once its prompt reached at least one
  alerts chat, so a prompt that reached none is posted on the next re-announcement; a restart
  forgets the set, so a request still pending is posted once more. Every copy addresses the same
  request id, so whichever is answered second is told the request is closed.
- **The timer skip / failure alert** fires when a pushed timer carries a `lastFailure` the bot did
  not hold and no pending retry, and never for a timer first seen — a reconnect's seed included. The
  decision and the words are [timers.md](timers.md)'s.
- **The timer forced-stop alert** fires when a pushed timer carries a `lastForcedStop` the bot did
  not hold whose stop ended a session besides the run's own, or could not list them. It follows the
  skip / failure alert's first-sighting rule; the decision and the words are
  [timers.md](timers.md)'s.

The eighth, the tunnel's **device login**, is sent by the `Start tunnel` handler through the same
`send_alert` ([../ux/tunnel.md](../ux/tunnel.md)).
