# Callback-data addressing (D146)

Telegram caps an inline button's `callback_data` at **64 bytes**. Every actionable thing in the bot
is such a button, so that cap decides how an action names its target. There are three addressing
forms, and which one a verb uses is a safety decision, not a size one.

## The primitives

`render.cb(verb, arg)` builds `<verb>:<arg>`; `render.cb2(verb, token, ref)` builds
`<verb>:<token>:<ref>`. Both route through `_guard_callback_data`, which **raises** on anything
over `CALLBACK_DATA_MAX` UTF-8 bytes rather than letting Telegram silently reject the button. The
guard is a backstop for a construction bug, not the bound: every shipped verb is provably inside the
limit at a max-length (57-char) controller-minted env id.

That headroom is thinner than it looks and it shapes the slugs. A max-length env id plus the colon
leaves **6 bytes** for a Form-1 verb, which is why restart is `rt` / `rtok` rather than a spelled-out
`restart`: a new env-level verb picks a short slug or it does not fit. The one Form-1 id that is not
an env id — the enrollment request id — is 22 characters by wire contract, so it is comfortable at
any verb length; that width was settled with the controller route rather than discovered here, which
is the point of settling it there.

The dispatcher peels the verb with one `partition(":")`; a two-argument verb partitions the remaining
`arg` on the next colon. Neither a hex token nor a row ref contains a colon, so the split
round-trips unambiguously.

## Form 1 — the target's own id inline

`e:<envId>`, `es:<envId>`, `stop:<envId>`, `rt:<envId>`, `ses:<envId>`, `cln:<envId>`, … Anything
acting on a **whole env** carries the env id in the data. It fits, and it makes a stale tap safe by
construction: the button names the env the operator was looking at, so an old broadcast's button
acts on that env or on nothing.

The env card has two openers: `es:` from the Stopped list, and `e:` from everywhere else, so the
card knows which list its `« Back` returns to ([../ux/navigation.md](../ux/navigation.md), D273).

This is why the issues notification's `Clean up` is a plain `cln:<envId>` — the cleanup is env-level
and bulk, so there is nothing to select and nothing to stash.

**The enrollment prompt is the other user, and its id is not an env's.** `enrok:<requestId>` /
`enrno:<requestId>` address a parked
[client-enrollment request](../../../controller/docs/architecture/client-enrollment.md). Inline is
not the cheap choice here, it is the safe one: the prompt is an **unsolicited broadcast**
that can sit on screen across a bot restart, which drops the in-memory `chat_data` a stash lives in
— and a stash miss degrades to `view_expired`, which for a request still inside its TTL would strand
an enrollment the operator is looking at and can still answer. The id is unguessable by construction
on the controller side, so it is safe to carry and safe to receive back.

## Form 2 — `<verb>:<envtok>:<ref>`, resolved through a message-scoped stash

Used by the four verbs that address an item **inside** an env: the session detail (`sesd`), the
session stop and its confirm (`sess`, `sessok`), and the launch-cwd pick (`sescw`). Embedding the env
id inline alongside a sub-item would overflow 64 bytes at a max-slug env id. The entry points that
*open* those screens — `ses` and `sesh` — are form 1: they name a whole env and need no stash to
recover it.

- **`envtok(env_id)`** is the `_ENVTOK_HEX`-wide prefix of the SHA-256 of the **full** env id.
  Deterministic, one-way, and wide enough that a collision across the handful of envs one chat
  touches is negligible. The width is a **safety** lever: a collision would reintroduce the wrong-env
  hazard the whole mechanism exists to close, which is why the narrower 6-hex env-id suffix — which
  two envs can legitimately share — is deliberately not used.
- **The slot is the token scoped to the message showing the screen** — `stash.screen_token(message_id,
  envtok)`. Callback data carries the env token alone, so without the message id a chat's two screens
  on one env would share a slot: an older Sessions list left behind by an `/envs` re-entry, and the
  screen the operator is actually on. Re-rendering either would then re-address the other's rows, and
  its Stop would name a session the operator never opened. The message id is on every callback query
  those rows arrive as, and on every message a pushed frame re-renders.
- **The stash.** Rendering a list and stashing `(env_id, items)` under that slot are **one act**
  (`sessions.render_sessions` / `render_headless` for the two session screens), in a per-flow
  `chat_data` dict — `SESSION_STASH`, `HEADLESS_STASH`, `CWD_CANDIDATES`, all in `stash.py` — bounded
  LRU by `stash_put` / `stash_get`. One act, because the list re-renders under the operator on every
  pushed session set ([event-rendering.md](event-rendering.md)): a re-render that left the old stash
  standing would let a tap resolve a row nobody saw. The ref therefore resolves against **the list on
  screen**, never against a fresh GET whose membership shifted the rows between render and tap.
- **The ref names the screen as well as the row.** An env's two session screens render into one
  message and so mint the same slot; they are kept apart by holding **separate stashes**, and
  `render.session_row_ref` / `parse_session_row_ref` is what picks between them — `3` is the Sessions
  list's fourth row, `h3` the Headless screen's. The ref rides the detail and the confirm verbatim, so
  the whole round trip knows which screen it came from and every `« Back` lands there.
- **Resolution and its two degrades.** A token **miss** — stale, LRU-evicted, or the whole `chat_data`
  lost to a bot restart — cannot recover an env id at all, so it degrades to the non-env-specific
  `render.view_expired()` terminal, releases the message's session-screen claim and acts on nothing. A
  **hit** whose index is out of range means the list shrank: that degrades *within* the known env,
  re-rendering the screen the ref came from or re-opening its picker. Neither path can act on a
  different env.
- **The bounds check is explicit** (`0 <= i < len`), never a bare `except IndexError`. Python wraps a
  negative index to the last element, so a never-legitimately-emitted `-1` would otherwise resolve
  silently to the wrong row instead of degrading.

A dict keyed by the slot is what makes this safe; a single slot would let env B's list overwrite it
and a stale env-A tap would then stop a session in env B.

## Form 3 — `<verb>:<gentoken>:<index>`, for a list with no env to scope by

Three flows use it: the `/create` repo picker (`r:`, its confirm `rok:` and the confirm's back
control `rbk:`), the clients screen (`cld:`, `clrv:`, `clrvok:`) and the Timers screens (`tmd:`,
`tmrun:`, `tmdel:`, `tmdlok:`; the list itself is the menu route `m:tmr`). They use the same lookup
and the same bounds guard as Form 2, but differ in what keys the stash and in how long it lives.

- **The key is a per-render generation token** — fresh random hex minted on every list render — because
  none of them has an env to derive a token from: the create flow has no env *yet*, and neither a
  named client nor a timer belongs to an env.
- **Each render replaces its stash wholesale** (`_CANDIDATES`, `_CLIENT_STASH`), so only the screen
  currently on the operator's display resolves. Where the env stashes keep one live entry per env,
  each of these keeps exactly one entry, period.

That single-generation retention is the point. A confirm left on screen after a newer picker rendered
carries a superseded token: its `Yes, create` **misses** and restarts the create flow, instead of
resolving its old index against a rewritten candidate list and building an environment for the wrong
repo. The clients screen carries the same hazard for the same reason — a mint or a revoke made
elsewhere reorders the list, so a stale `Yes, revoke` resolving its index against the new one would
revoke a different client's credential. The picker's title rides in the stash value alongside the
candidates, so `confirm_back` re-renders the exact picker the operator came from — recents or matches
— with no controller call.

The two flows differ in how a miss recovers, and both recover to something that acts on nothing. The
picker restarts the create flow. A client tap — a superseded generation **or** an out-of-range index,
which are one case here because there is no env to degrade *within* — lands on `view_expired`, the
same terminal a Form-2 token miss takes.

**The Timers list keeps one generation per message instead** (`TIMER_STASH`, keyed by the message
id), because the stream re-renders it under the operator on every timer frame
([timers.md](timers.md)): a chat-wide slot would let a list re-rendered in one message re-address the
timer detail open in another. Rendering and stashing are one act (`timers.render_timer_list`), and a
re-render replaces its message's slot, keeping the token when the row order is unchanged, so a tap
racing an unchanged re-render still resolves the timer its row showed. The detail, its confirm and
both actions carry the row's `<gentoken>:<index>` on. A miss — a superseded generation, a restart, a
bad index — and a hit whose timer has since departed both land on the Timers list as it now stands
and act on nothing: the list is always there to return to, so there is no terminal to strand the
operator on.

## What a new action should do

Env-level and bodyless → form 1, and any other target whose id is bounded by the wire contract and
whose button may outlive the bot's memory. Addressing a sub-item of an env → form 2: stash in the
same act as the render, and scope the slot to the message. Only reach for form 3 if the flow genuinely
has no env to scope by. In every case, resolve from the stash and degrade on a miss; never re-fetch
and index into the fresh result.
