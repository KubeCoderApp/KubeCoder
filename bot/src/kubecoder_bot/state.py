"""The only state the bot keeps: ephemeral UI/workflow state (D040).

Three pieces, all in memory and all disposable — the bot reconciles real env state from
the controller (D024), so losing this on restart is harmless:

- **Per-chat workflow state** — whether a chat is mid-``/create`` (awaiting a repo) and
  the repo candidate list currently shown (buttons reference repos by index, so the list
  must be remembered to resolve a tap).
- **Env→message tracking** — which Telegram message renders a given env, per chat, so a
  lifecycle event can edit that message in place instead of posting a new one.
- **Event de-duplication** — a bounded set of seen event ids; surface ② is at-least-once,
  so a redelivered ``id`` must render at most once (R4/R7, D025).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field

from kubecoder_contracts import RepoItem

SEEN_EVENTS_MAX = 2000


@dataclass
class ChatState:
    """Ephemeral workflow state for one chat."""

    awaiting_repo: bool = False
    candidates: list[RepoItem] = field(default_factory=list)


class BotState:
    def __init__(self, seen_max: int = SEEN_EVENTS_MAX) -> None:
        self._chats: dict[int, ChatState] = {}
        # env_id -> {chat_id: message_id}: the message rendering this env in each chat.
        self._env_messages: dict[str, dict[int, int]] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_max = seen_max

    # --- per-chat workflow state -------------------------------------------------------

    def chat(self, chat_id: int) -> ChatState:
        return self._chats.setdefault(chat_id, ChatState())

    def reset_workflow(self, chat_id: int) -> None:
        """Drop out of any in-progress workflow (e.g. ``/start`` mid-``/create``)."""
        state = self.chat(chat_id)
        state.awaiting_repo = False
        state.candidates = []

    def begin_create(self, chat_id: int, candidates: list[RepoItem]) -> None:
        state = self.chat(chat_id)
        state.awaiting_repo = True
        state.candidates = list(candidates)

    def set_candidates(self, chat_id: int, candidates: list[RepoItem]) -> None:
        self.chat(chat_id).candidates = list(candidates)

    def candidate(self, chat_id: int, index: int) -> RepoItem | None:
        candidates = self.chat(chat_id).candidates
        if 0 <= index < len(candidates):
            return candidates[index]
        return None

    def is_awaiting_repo(self, chat_id: int) -> bool:
        return self.chat(chat_id).awaiting_repo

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
