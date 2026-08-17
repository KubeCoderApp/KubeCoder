"""The bot-global state the bot keeps: ephemeral message tracking and event de-dup
(D040). All of it lives in memory and is disposable — the bot reconciles real env state from
the controller (D024), so losing this on restart is harmless:

- **Env→message tracking** — which Telegram message renders a given env, per chat, so a
  surface-② event can edit that message in place instead of posting a new one.
- **List→message tracking** — which message renders the fleet-wide env list, per chat, so a
  surface-② event re-renders it in place too. A list message has no single env id, so it is
  keyed by chat rather than living in the env map; the two are mutually exclusive on one
  message, because one message renders one view.
- **Event de-duplication** — a bounded set of seen event ids; surface ② is at-least-once,
  so a redelivered ``id`` must render at most once (R4/R7, D025).

The per-chat ``/create`` workflow state (whether a chat is awaiting a repo, and its repo
candidate list) lives in the PTB :class:`~telegram.ext.ConversationHandler` and
``context.chat_data`` — not here.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict

SEEN_EVENTS_MAX = 2000


class BotState:
    def __init__(self, seen_max: int = SEEN_EVENTS_MAX) -> None:
        # env_id -> {chat_id: message_id}: the message rendering this env in each chat.
        self._env_messages: dict[str, dict[int, int]] = {}
        # chat_id -> message_id: the message rendering the fleet-wide env list in that chat.
        self._list_messages: dict[int, int] = {}
        # Every writer of a list message holds this across BOTH resolving the fleet and writing
        # it — the event refresh and the handler's own render alike. The list is fleet-wide while
        # an event carries one env, so the event path's per-env serialization does not reach it:
        # two writers that each resolved their own fleet can land in either order, and the older
        # one landing last leaves the list behind the fleet. Holding the lock across the pair
        # makes the last write the one that read the fleet last.
        self.list_lock = asyncio.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_max = seen_max

    # --- env → message tracking --------------------------------------------------------

    def track_message(self, env_id: str, chat_id: int, message_id: int) -> None:
        """Remember that ``message_id`` in ``chat_id`` renders ``env_id`` (latest wins). The
        message stops being the chat's env list if it was one: a card the operator tapped into
        must not be re-rendered as the list it came from."""
        self._env_messages.setdefault(env_id, {})[chat_id] = message_id
        self.untrack_list_message(chat_id, message_id)

    def messages_for(self, env_id: str) -> list[tuple[int, int]]:
        return list(self._env_messages.get(env_id, {}).items())

    def untrack_env(self, env_id: str) -> None:
        self._env_messages.pop(env_id, None)

    # --- env list → message tracking ---------------------------------------------------

    def track_list_message(self, chat_id: int, message_id: int) -> None:
        """Remember that ``message_id`` in ``chat_id`` renders the env list (latest wins per
        chat), and drop every env's claim on that same message — a message that has become the
        list must not be re-rendered as the env card it used to be."""
        self._list_messages[chat_id] = message_id
        for chats in self._env_messages.values():
            if chats.get(chat_id) == message_id:
                del chats[chat_id]

    def list_messages(self) -> list[tuple[int, int]]:
        return list(self._list_messages.items())

    def untrack_list_message(self, chat_id: int, message_id: int) -> None:
        """Drop the chat's list claim when ``message_id`` is the message holding it — that message
        has been rewritten into another view. Keyed on the message, so a route acting on an older
        message never retires a newer list."""
        if self._list_messages.get(chat_id) == message_id:
            del self._list_messages[chat_id]

    # --- event de-duplication ----------------------------------------------------------

    def mark_seen(self, event_id: str) -> bool:
        """Record an event id; return ``True`` if it is new, ``False`` if already seen."""
        if event_id in self._seen:
            return False
        self._seen[event_id] = None
        if len(self._seen) > self._seen_max:
            self._seen.popitem(last=False)
        return True
