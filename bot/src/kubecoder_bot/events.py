"""Surface ② (controller → bot) event rendering.

This is **not** a Telegram handler — it's driven by the ``/callbacks`` sink's background
task (see :mod:`kubecoder_bot.app`). It edits the env's tracked message(s) in place, or
broadcasts a fresh message to the allow-listed chats for an env it hasn't rendered yet
(created out-of-band, or seen post-restart) — R4/R7. De-duplication by event ``id`` happens
at the sink (D025), so by the time we render an event it is new.
"""

from __future__ import annotations

import logging

from telegram import Bot

from kubecoder_contracts import (
    AgentNotificationData,
    EnvironmentDeletedData,
    EventEnvelope,
    EventType,
)

from . import render
from .config import Settings
from .messaging import send_or_edit
from .render import RenderedMessage
from .state import BotState

logger = logging.getLogger(__name__)

# Surface ② event → the status header *word* that overrides the env's synthesized word, so
# the ready-vs-resumed distinction survives (deleted is special-cased). The header *icon*
# comes from the status-icon map in render.env_detail, so it is never doubled up.
_EVENT_HEADER_WORD = {
    EventType.provisioning: "Creating…",
    EventType.ready: "Ready",
    EventType.started: "Resumed",
    EventType.stopped: "Stopped",
    EventType.error: "Failed",
    EventType.restarted: "Restarted",
}


class EventRenderer:
    """Renders surface ② lifecycle events to Telegram, given the PTB ``bot`` and the
    bot-global state."""

    def __init__(self, bot: Bot, state: BotState, settings: Settings) -> None:
        self.bot = bot
        self.state = state
        self.settings = settings

    async def handle_event(self, envelope: EventEnvelope) -> None:
        if envelope.type == EventType.deleted:
            data = envelope.data
            repo = data.repo if isinstance(data, EnvironmentDeletedData) else ""
            name = data.name if isinstance(data, EnvironmentDeletedData) else None
            label = render.display_label_or(name, envelope.env_id)
            await self._render_event(
                envelope.env_id, render.deleted(envelope.env_id, label, repo), broadcast=False
            )
            self.state.untrack_env(envelope.env_id)
            return
        if envelope.type == EventType.agent_notification:
            data = envelope.data
            message = data.message if isinstance(data, AgentNotificationData) else ""
            name = data.name if isinstance(data, AgentNotificationData) else None
            label = render.display_label_or(name, envelope.env_id)
            await self._broadcast_fresh(
                render.agent_notification(envelope.env_id, label, message)
            )
            return
        env = envelope.data  # full Environment snapshot for every non-deleted event
        rendered = render.env_detail(
            env,
            header_word=_EVENT_HEADER_WORD.get(envelope.type),
            headlamp_logs_url=self.settings.headlamp_logs_url,
        )
        await self._render_event(
            envelope.env_id,
            rendered,
            broadcast=True,
            silent=envelope.type != EventType.error,
        )
        # Dead-weight repo copies surface on a controller-driven resume only (slice 058, C1):
        # ``environment.started`` fires on every completed resume (manual AND auto-start), so this
        # gives one notification per start without double-firing (the handler /start response does
        # NOT surface it). It is a SECOND, standalone fresh broadcast — distinct from the detail
        # card edited above — carrying one Delete control per reported copy. An empty report → no
        # notification.
        if envelope.type == EventType.started and env.dead_weight_copies:
            await self._broadcast_fresh(render.deadweight_notification(env))

    async def _render_event(
        self, env_id: str, rendered: RenderedMessage, *, broadcast: bool, silent: bool = False
    ) -> None:
        """Edit the env's tracked message(s) in place, or — when ``broadcast`` and nothing is
        tracked — post a fresh broadcast to every allow-listed chat. ``silent`` applies only to
        the fresh broadcast (BT-07): a routine lifecycle broadcast is silent, an
        ``environment.error`` is loud. Edits inherently never notify, so ``silent`` is ignored on
        the edit path. ``silent`` stays an opaque bool here — the EventType→loudness decision is
        made in :meth:`handle_event`, keeping this method ignorant of event types."""
        targets = self.state.messages_for(env_id)
        if targets:
            for chat_id, message_id in targets:
                await self._edit_safe(chat_id, message_id, rendered)
        elif broadcast:
            # Env we've never rendered: announce it to every allow-listed chat and remember
            # the message for future edits.
            for chat_id in self.settings.allowed_chat_ids:
                try:
                    message_id = await send_or_edit(
                        self.bot, chat_id, rendered, disable_notification=silent
                    )
                    self.state.track_message(env_id, chat_id, message_id)
                except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                    logger.warning("failed to post event to chat %s", chat_id, exc_info=True)

    async def _broadcast_fresh(self, rendered: RenderedMessage) -> None:
        """Post a *fresh, untracked* message to every allow-listed chat — reuses
        ``send_or_edit``'s fresh-send with the same per-chat error isolation as the lifecycle
        broadcast, but never consults or updates the env's tracked detail snapshot. Used for
        ``agent.notification``, which is a standalone message, not an edit-in-place lifecycle
        snapshot."""
        for chat_id in self.settings.allowed_chat_ids:
            try:
                await send_or_edit(self.bot, chat_id, rendered)
            except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                logger.warning("failed to post notification to chat %s", chat_id, exc_info=True)

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> None:
        try:
            await send_or_edit(self.bot, chat_id, rendered, message_id)
        except Exception:  # noqa: BLE001 — message may be gone/old; reconcile handles drift
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
