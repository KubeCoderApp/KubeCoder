"""The bot-global state the bot keeps: ephemeral env→message tracking and event de-dup
(D040). Both live in memory and are disposable — the bot reconciles real env state from
the controller (D024), so losing this on restart is harmless:

- **Env→message tracking** — which Telegram message renders a given env, per chat, so a
  lifecycle event can edit that message in place instead of posting a new one.
- **Event de-duplication** — a bounded set of seen event ids; surface ② is at-least-once,
  so a redelivered ``id`` must render at most once (R4/R7, D025).

The per-chat ``/create`` workflow state (whether a chat is awaiting a repo, and its repo
candidate list) lives in the PTB :class:`~telegram.ext.ConversationHandler` and
``context.chat_data`` — not here.
"""

from __future__ import annotations

from collections import OrderedDict

SEEN_EVENTS_MAX = 2000


class BotState:
    def __init__(self, seen_max: int = SEEN_EVENTS_MAX) -> None:
        # env_id -> {chat_id: message_id}: the message rendering this env in each chat.
        self._env_messages: dict[str, dict[int, int]] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_max = seen_max

    # --- env → message tracking --------------------------------------------------------

    def track_message(self, env_id: str, chat_id: int, message_id: int) -> None:
        """Remember that ``message_id`` in ``chat_id`` renders ``env_id`` (latest wins)."""
        self._env_messages.setdefault(env_id, {})[chat_id] = message_id

    def messages_for(self, env_id: str) -> list[tuple[int, int]]:
        return list(self._env_messages.get(env_id, {}).items())

    def untrack_env(self, env_id: str) -> None:
        self._env_messages.pop(env_id, None)

    # --- event de-duplication ----------------------------------------------------------

    def mark_seen(self, event_id: str) -> bool:
        """Record an event id; return ``True`` if it is new, ``False`` if already seen."""
        if event_id in self._seen:
            return False
        self._seen[event_id] = None
        if len(self._seen) > self._seen_max:
            self._seen.popitem(last=False)
        return True
