# Callback-data addressing (D146)

Telegram caps an inline button's `callback_data` at **64 bytes**. Every actionable thing in the bot
is such a button, so that cap decides how an action names its target. There are three addressing
forms, and which one a verb uses is a safety decision, not a size one.

## The primitives

`render.cb(verb, arg)` builds `<verb>:<arg>`; `render.cb2(verb, token, index)` builds
`<verb>:<token>:<index>`. Both route through `_guard_callback_data`, which **raises** on anything
over `CALLBACK_DATA_MAX` UTF-8 bytes rather than letting Telegram silently reject the button. The
guard is a backstop for a construction bug, not the bound: every shipped verb is provably inside the
limit at a max-length (57-char) controller-minted env id.

That headroom is thinner than it looks and it shapes the slugs. A max-length env id plus the colon
leaves **6 bytes** for a Form-1 verb, which is why restart is `rt` / `rtok` rather than a spelled-out
`restart`: a new env-level verb picks a short slug or it does not fit.

The dispatcher peels the verb with one `partition(":")`; a two-argument verb partitions the remaining
`arg` on the next colon. Neither a hex token nor an integer index contains a colon, so the split
round-trips unambiguously.

## Form 1 — the env id inline

`e:<envId>`, `stop:<envId>`, `rt:<envId>`, `ses:<envId>`, `cln:<envId>`, … Anything acting on a
**whole env** carries the env id in the data. It fits, and it makes a stale tap safe by construction:
the button names the env the operator was looking at, so an old broadcast's button acts on that env
or on nothing.

This is why the issues notification's `Clean up` is a plain `cln:<envId>` — the cleanup is env-level
and bulk, so there is nothing to select and nothing to stash.

## Form 2 — `<verb>:<envtok>:<index>`, resolved through a token-keyed stash

Used by the six verbs that address an item **inside** an env: the session detail, session stop and
clear plus their two confirms, and the launch-cwd pick. Embedding the env id inline alongside a
sub-item would overflow 64 bytes at a max-slug env id.

- **`envtok(env_id)`** is the `_ENVTOK_HEX`-wide prefix of the SHA-256 of the **full** env id.
  Deterministic, one-way, and wide enough that a collision across the handful of envs one chat
  touches is negligible. The width is a **safety** lever: a collision would reintroduce the wrong-env
  hazard the whole mechanism exists to close, which is why the narrower 6-hex env-id suffix — which
  two envs can legitimately share — is deliberately not used.
- **The stash.** When a list renders, the handler stores `(env_id, items)` under that env's token in
  a per-flow `chat_data` dict (`_SESSION_STASH`, `_CWD_CANDIDATES`), bounded LRU by `_stash_put` /
  `_stash_get`. The index therefore resolves against **the list the operator saw**, never against a
  fresh GET whose membership changed and shifted the rows between render and tap.
- **Resolution and its two degrades.** A token **miss** — stale, LRU-evicted, or the whole `chat_data`
  lost to a bot restart — cannot recover an env id at all, so it degrades to the non-env-specific
  `render.view_expired()` terminal and acts on nothing. A **hit** whose index is out of range means
  the list shrank: that degrades *within* the known env, re-rendering its list or re-opening its
  picker. Neither path can act on a different env.
- **The bounds check is explicit** (`0 <= i < len`), never a bare `except IndexError`. Python wraps a
  negative index to the last element, so a never-legitimately-emitted `-1` would otherwise resolve
  silently to the wrong row instead of degrading.

A dict keyed by the token is what makes this safe; a single slot would let env B's list overwrite it
and a stale env-A tap would then stop or clear a session in env B.

## Form 3 — `<verb>:<gentoken>:<index>`, the `/create` picker

The repo picker (`r:`), its confirm (`rok:`) and the confirm's back control (`rbk:`) use the same
lookup and the same bounds guard, but differ in what keys the stash and in how long it lives.

- **The key is a per-render generation token** — fresh random hex minted by `_stash_candidates` on
  every picker render — because the create flow has **no env yet** to derive a token from.
- **Each render replaces `_CANDIDATES` wholesale**, so only the picker currently on screen resolves.
  Where the env stashes keep one live entry per env, this keeps exactly one entry, period.

That single-generation retention is the point. A confirm left on screen after a newer picker rendered
carries a superseded token: its `Yes, create` **misses** and restarts the create flow, instead of
resolving its old index against a rewritten candidate list and building an environment for the wrong
repo. The picker's title rides in the stash value alongside the candidates, so `confirm_back`
re-renders the exact picker the operator came from — recents or matches — with no controller call.

## What a new action should do

Env-level and bodyless → form 1. Addressing a sub-item of an env → form 2, and stash at render time.
Only reach for form 3 if the flow genuinely has no env to scope by. In every case, resolve from the
stash and degrade on a miss; never re-fetch and index into the fresh result.
