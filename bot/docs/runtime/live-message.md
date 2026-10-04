# The live message: one per UI chat, below the carriers `/start` keeps (D286)

A UI chat holds **one live message** at a time — the bot message showing the screen the operator is
on — and, above it, the **keyboard carriers** `/start` left. The operator ruled the shape: the UI
chat shows the UI reachable from Home and nothing else, its view kept to a single message by
rewriting the last one or deleting the one before, best effort; the bot never deletes a message of
the operator's, and the action bar is how the UI comes back into view when the operator has written
below it. The carrier is the one bot message kept beside the live one: the welcome each `/start`
leaves above the app's message, linking the manual and carrying the action bar, never deleted, so
the bar it installed stays ([../ux/navigation.md](../ux/navigation.md), D093). Nothing else lands in
a UI chat for long: alerts go to the alerts chats ([../conventions.md](../conventions.md), D285),
and a refusal or an error is a banner on the view ([../ux/refusals.md](../ux/refusals.md)).

## The record

`BotState` (`state.py`) holds a `ChatLive` per UI chat the bot has written to since it started. Its
`live` is a `Live(message_id, view, rendered)`: the message, the view it shows, and what the bot last
wrote to it with no banner — `None` when the message was made live without a write (Run now, below).
The view is what a stream repaint tests a change against ([event-rendering.md](event-rendering.md))
and what a re-send renders again:

| View | Shows |
| --- | --- |
| `EnvListView(which)` | one of the two env lists |
| `EnvView(env_id, origin, screen, …)` | a screen of one env — `EnvScreen` `card`, `dialog` (a lifecycle confirm, the rename prompt or the launch-folder picker, `Dialog` naming which), `sessions`, `headless`, or `session` (one session's detail or stop confirm, by its row ref) — and the list its card came from |
| `TimersView(screen, timer_id, token, index)` | the Timers list, a timer's detail or its delete confirm |
| `ClientsView(screen, token, index)` | the clients list, a client's detail or its revoke confirm |
| `CreateView(token, index)` | the create flow's picker generation, or the confirm of one row |
| `StaticView` | `HOME` or `CAPACITY` |

All of it is in memory and as disposable as the rest of the bot's state (D024): a restart forgets
every chat's live message ([http-service.md](http-service.md)).

## One writer: `_show`

Every view a handler renders is written through `handlers._show(context, chat_id, message_id, view,
rendered, *, banner=None)` — a banner through the `_write` beneath it — which writes
it and makes the message written the chat's live message:

- **A tap** passes the tapped message's id, and the view is edited into it in place.
- **Anything the operator sends** — a bar press, a typed line, a command — passes no id, or
  `Below(live_id)` where the live view is rendered again: the view is sent **fresh and silent** below
  what the operator sent ([message-path.md](message-path.md)).
- **An edit Telegram refuses because the message is gone** (`messaging.is_gone`) falls back to that
  fresh send. Any other refusal raises.
- **A fresh send carries no action bar**, whether or not a live message is known. `start` sends the
  keyboard carrier itself and then writes Home through `_show`; the carrier is never recorded, so it
  never becomes the live message and nothing edits it.

`_make_live` then records the message and deletes the live message it replaces
(`messaging.delete_message`). That delete is the only one the bot makes, so it deletes nothing it did
not send, and no carrier either: the operator's own lines, the typed answer to a prompt included,
stay where they are.

**What addresses the old message moves to the new one.** A view rendered for one message and written
to another — re-sent below it, or sent fresh after a gone edit — carries stash slots keyed by the
first message's id ([callback-data.md](callback-data.md)). `_moved` re-addresses them
(`stash.move_message`), and the rename prompt's id with them, so the controls on the new message
resolve.

**Best effort, by Telegram's limits.** A bot may delete its own message for 48 hours; a delete
refused — too old, already gone — is logged and the message stays. A restart forgets the live
message: the next tap makes the tapped message live, the next send a fresh one with no carrier above
it, and a message left from before the restart stays in the chat. The carriers stay with the rest and
still hold the bar; a chat that has lost it gets it back with `/start`.

**A tap on a message that is not live** edits that message, which becomes the live message, and the
one live before it is deleted. Run now makes the tapped timer detail live without writing it, as it
stands, and leaves the run's own frames to repaint it ([timers.md](timers.md)). A refused tap on a
message that is not live is bannered in place and kept out of the record
([../ux/refusals.md](../ux/refusals.md)).

## The chat lock

Every UI handler is registered wrapped in `_holding_chat`, which holds the chat's `ChatLive.lock`
for the handler's whole run — the lock the stream's repaint takes before it writes the live message
([event-rendering.md](event-rendering.md), D142). A delegate a handler calls is not wrapped again,
since `asyncio.Lock` is not reentrant. The gate and the alert buttons are not wrapped: neither
writes a live message ([handler-topology.md](handler-topology.md)).

The lock also tells the repaint what a handler's write already shows. `_show` reports the write
(`ChatLive.handler_wrote`); when the handler ends having written and no frame was marked while it
held the lock, the changes pending from before it moved to `ChatLive.shown`
(`ChatLive.end_handler`). The handler resolved its view after the frames behind them were folded
in, so repainting from them could land nothing newer than its write — and an older view than one it
fetched. The repaint therefore renders none of them, and still backs the view out on a departure
among them, since a view rendered from a stash or a dropped session set shows no departure. A
change marked while the handler ran stays pending, to be tested against the view it left live.
`_write`, the path a banner takes, reports no write: a re-render of what the live message already
showed leaves the pending changes to the repaint.

## Re-sending the live view

`resend_view` answers anything the operator sends that names no screen — an unknown command, stray
text, a non-text message, and mid-flow a forward
([handler-topology.md](handler-topology.md)). `_resend` renders the live view again below it, through
the handler that renders that view, so it reads what that handler reads: a fresh fetch for the env
list, the card, the clients list and the Capacity view, and what the stream last pushed for the
session and Timers screens. A chat with no live message
known gets Home. A create or rename screen whose flow has ended renders where its way out leads —
Home for a spent create, the card for a spent rename prompt.
