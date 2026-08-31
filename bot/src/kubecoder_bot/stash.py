"""The token-keyed per-chat stashes behind the two-argument callback verbs (D146).

Telegram caps ``callback_data`` at 64 bytes, so a button acting on an item **inside** an
environment carries ``<verb>:<envtok>:<index>`` and the list that index runs into is kept here, on
``chat_data``, keyed by that env's token. The index therefore resolves against **the list the
operator saw**, never against a fresh read whose membership changed and shifted the rows between
render and tap.

A dict keyed by the token is what makes this safe: a single slot would let env B's list overwrite it
and a stale env-A tap would then act inside env B. Each stash is bounded LRU, and eviction is safe
— an evicted token misses and degrades, it never mis-resolves.

The ``/create`` repo picker and the clients screen have no env to scope a token by and key their own
stashes by a per-render generation token instead; they reuse :func:`stash_get` and own their keys.
The whole addressing rule is ``docs/runtime/callback-data.md``.
"""

from __future__ import annotations

SESSION_STASH = "session_stash"  # chat_data: {envtok: (env_id, list[SessionView])}
CWD_CANDIDATES = "cwd_candidates"  # chat_data: {envtok: (env_id, list[str])} — picker candidates

# Bound on each token-keyed stash. A single operator interacts with a handful of envs, so this is
# never reached in practice; it only backstops unbounded growth.
STASH_MAX = 16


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
