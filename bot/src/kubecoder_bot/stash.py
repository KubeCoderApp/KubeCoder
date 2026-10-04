"""The token-keyed per-chat stashes behind the two-argument callback verbs (D146).

Telegram caps ``callback_data`` at 64 bytes, so a button acting on an item **inside** an
environment carries ``<verb>:<envtok>:<index>`` and the list that index runs into is kept here, on
``chat_data``, in a slot that token addresses. The index therefore resolves against **the list the
operator saw**, never against a fresh read whose membership changed and shifted the rows between
render and tap.

A dict keyed by the token is what makes this safe: a single slot would let env B's list overwrite it
and a stale env-A tap would then act inside env B. The token is scoped to the message showing the
screen (:func:`screen_token`), because one chat can hold two of an env's screens at once. Each stash
is bounded LRU, and eviction is safe — an evicted token misses and degrades, it never mis-resolves.

An env's two session screens render into one message and so mint the same slot: they are kept apart
by holding **separate stashes**, one each, so a row ref naming its screen
(:func:`kubecoder_bot.render.parse_session_row_ref`) is what picks the list an index runs into.

The ``/create`` repo picker and the clients screen have no env to scope a token by and key their own
stashes by a per-render generation token instead. The picker reuses :func:`stash_get` under its own
key; the clients screen keeps a single-generation dict and hand-rolls its lookup, so it shares this
module's addressing rule but none of its code. The Timers list has no env either: its rows carry a
generation token too, but the stream re-renders the list under the operator, so its stash holds one
generation per MESSAGE (:data:`TIMER_STASH`) — a list re-rendered in one message never re-addresses
the timer detail open in another.
The whole addressing rule is ``docs/runtime/callback-data.md``.
"""

from __future__ import annotations

SESSION_STASH = "session_stash"  # chat_data: {slot: (env_id, list[SessionView])} — Sessions
HEADLESS_STASH = "headless_stash"  # chat_data: {slot: ...} — the Headless screen's own rows
CWD_CANDIDATES = "cwd_candidates"  # chat_data: {slot: (env_id, list[str])} — picker candidates
TIMER_STASH = "timer_stash"  # chat_data: {str(message_id): (gentoken, list[timer_id])} — Timers

# Bound on each token-keyed stash. A single operator interacts with a handful of envs across a
# handful of messages, so this is never reached in practice; it only backstops unbounded growth.
STASH_MAX = 16


def screen_token(message_id: int, token: str) -> str:
    """The stash slot an env's session screen mints and resolves under: its callback token scoped
    to the message showing it.

    Callback data carries the env's token alone, so without the message id a chat's two screens on
    one env share one slot — an older Sessions list left behind by an ``/envs`` re-entry and the
    detail the operator is actually on. Re-rendering either would then re-address the other's rows,
    and its Stop would name a session the operator never opened. The message id is on every callback
    query those rows arrive as, and on every message the stream re-renders."""
    return f"{message_id}:{token}"


def move_message(chat_data: dict, old: int, new: int) -> None:
    """Re-address every slot scoped to message ``old`` to message ``new``: a view rendered for
    ``old`` was written to ``new`` instead, and its controls resolve against the slot of the message
    they sit on. ``old`` keeps none, so a control left on it misses rather than resolving."""
    prefix = f"{old}:"
    for key in (SESSION_STASH, HEADLESS_STASH, CWD_CANDIDATES):
        stash = chat_data.get(key)
        if not isinstance(stash, dict):
            continue
        for slot in [slot for slot in stash if slot.startswith(prefix)]:
            stash_put(chat_data, key, f"{new}:{slot.removeprefix(prefix)}", stash.pop(slot))
    timers = chat_data.get(TIMER_STASH)
    if isinstance(timers, dict) and str(old) in timers:
        stash_put(chat_data, TIMER_STASH, str(new), timers.pop(str(old)))


def stash_put(chat_data: dict, key: str, token: str, value: tuple) -> None:
    """Store ``value`` under ``token`` in the ``key`` stash on ``chat_data``, bounding it LRU."""
    stash = chat_data.get(key)
    if not isinstance(stash, dict):
        stash = chat_data[key] = {}
    stash.pop(token, None)  # re-insert last so the oldest token is evicted first
    stash[token] = value
    while len(stash) > STASH_MAX:
        del stash[next(iter(stash))]


def stash_get(chat_data: dict, key: str, token: str) -> tuple | None:
    """The ``(env_id, items)`` stashed under ``token`` in the ``key`` stash, or ``None`` on a miss
    (no stash yet / evicted / a foreign or stale token) — the caller degrades to recovery, never
    to another env."""
    stash = chat_data.get(key)
    return stash.get(token) if isinstance(stash, dict) else None
