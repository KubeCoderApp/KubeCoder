# Typed input: the placeholder, and retiring the message it supersedes (D173)

The bot has exactly **two** flows that read typed operator text — the `/create` fuzzy search
(`search_repos`) and the rename capture (`rename_capture` → `_do_rename`). Both are shaped by one
Telegram constraint, and both leave behind a message that has to be retired.

## Placeholder-then-fresh-send

Each typed flow renders in three steps:

1. **Fresh-send a placeholder** — `render.searching_placeholder(query)` or
   `render.renaming_placeholder()` — **before** the controller call. It carries the reply keyboard and
   no inline buttons.
2. **Call the controller.**
3. **Fresh-send the result as a new message below the placeholder** — the matches picker, the
   refreshed env card, or a refusal — carrying its own inline keyboard. The placeholder is **left in
   place**.

The placeholder's fresh send buys two things. The action bar is back the instant the operator hits
send, because a reply keyboard can only ride a fresh send and is chat-level state that survives
everything after it. And the result lands **below** the operator's typed message instead of in a card
that has scrolled above it.

The result cannot land *on* the placeholder, twice over: a message sent carrying a reply keyboard
cannot be edited at all (`BadRequest: Message can't be edited`), and one `reply_markup` per message
means the result's inline keyboard could not share a message with the bar anyway. That same rule is
why the placeholder itself carries no inline buttons — `send_or_edit` prefers the reply keyboard, so
one added there would be silently dropped
([../runtime/message-path.md](../runtime/message-path.md)).

This is **typed-input-only**. A button flow already has the tapped card on screen to edit in place and
gets no placeholder — including the rename prompt's own `Clear`, which is a tap routing into the same
`_do_rename` (hence its `typed` flag).

## Consume, or keep the navigation

A prompt or dialog whose flow has ended must never be left holding a control that is dead or harmful.
What replaces it turns on one question: **did the live view move to a different message?** Nothing is
deleted either way — the bot has no delete path.

| Flow                          | Spent message      | Becomes                                    | Live view moved? |
| ----------------------------- | ------------------ | ------------------------------------------ | ---------------- |
| Typed rename, success         | the rename prompt  | `renamed_line()` — button-less             | **Yes** — the card is a new message below |
| Typed rename, terminal refusal| the rename prompt  | `rename_not_applied()` — keeps `« Back`    | **No** — no card was created              |

**When the view moved, the spent message is *consumed*: button-less** (`_consume`). That closes two
concrete holes rather than being tidiness. A surviving **`Clear`** is *dead*: `renclr:` is registered
only in the conversation's `AWAITING_NAME` state, so after `END` it falls through to the catch-all
callback handler, which has no `renclr` branch — it acks and does nothing. A surviving **`« Back`** is
worse than dead: `e:<env_id>` falls to that same catch-all → `_show_env`, which calls
`track_message`, and tracking is **latest-wins per chat** — so one tap re-points every subsequent
pushed-state edit at the stale message *above* the live card. A message with no buttons has neither
problem by construction.

**When the view did not move, stripping the navigation would be a regression** (`_retire_prompt`,
deliberately not `_consume`). A terminal rename refusal creates no card, so the prompt is still the
env's only, still-tracked message. Only its `Clear` is dead; its `« Back` re-tracks the id it already
holds — a no-op — and re-renders the detail, which is a working recovery control. Consuming it
button-less would trade one dead button for a dead end. Retiring it in place also avoids re-rendering
the env detail into it, which would need a second `get_environment` — and the refusals reaching this
path include `controller-unreachable` and 5xx, precisely the cases where that GET also fails and would
dump a spurious "Something went wrong" on top of the real reason.

The **`name-conflict`** refusal is a third case: it stays in `AWAITING_NAME`, so the prompt is still
*live*, not spent, and is left untouched entirely. The operator's next typed name is a retry driven
from it, and that retry sends its own placeholder — unless something else reaches the chat first,
which ends the rename as it ends any waiting flow ([navigation.md](navigation.md)).

## Move the tracking before you consume

The order is load-bearing, not stylistic. A consume is a full Telegram round-trip, and the fleet
subscription's renders interleave with it: it runs as its own task on the same loop, and
`_render_frame` edits whatever `messages_for()` returns. So **while the spent message is still the
tracked one, a frame edits it** — and landing *after* the consume, that turns it back into a full env
card, leaving two live cards with the stale upper one carrying the very `« Back` that re-captures the
tracking, and overwriting the outcomes report entirely.

`_do_rename` therefore **sends, tracks, then consumes**: the fresh env card is sent and tracked
before the prompt is consumed. That makes the consume the guaranteed *last* write to the spent
message, which is what makes the race self-correcting — a frame absorbed while the card send is in
flight is simply overwritten, and the transient is a status the operator was about to see anyway.

The tapped lifecycle flows need none of this, restart included: each **edits the dialog in place**
into the refreshed env card (`_lifecycle` → `send_or_edit` on the same `message_id`), so the live
view never moves and there is no second message to consume — which is why a restart, whose state
frames are *guaranteed* to be in flight, still needs no ordering rule of its own.

One degrade worth knowing: a rename whose stash was lost to a restart mid-capture has no prompt
message id. The consume then does nothing (there is nothing to retire), and the tapped path's fresh
send is left **untracked** rather than tracking `None` — an untracked env simply broadcasts fresh on
its next state frame.

That the action bar stays visible for the chat is Telegram *client* behaviour the in-process transport
cannot prove. The suite pins the payloads — including Telegram's refusal to edit a bar-carrying
message, and the ordering above via frames delivered from inside an in-flight request
([../test-harness.md](../test-harness.md)); visibility is a hand-verified live check on deploy.
