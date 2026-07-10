"""Surface ② (controller → bot) event rendering.

This is **not** a Telegram handler — it's driven by the ``/callbacks`` sink's background
task (see :mod:`kubecoder_bot.app`). It edits the env's tracked message(s) in place, or
broadcasts a fresh message to the allow-listed chats for an env it hasn't rendered yet
(created out-of-band, or seen post-restart) — R4/R7. De-duplication by event ``id`` happens
at the sink (D025), so by the time we render an event it is new.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from telegram.error import BadRequest
from telegram.ext import Application

from kubecoder_contracts import (
    AgentNotificationData,
    EnvironmentDeletedData,
    EventEnvelope,
    EventType,
)

from . import render
from .config import Settings
from .handlers import _DEADWEIGHT_STASH, _stash_put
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

    def __init__(self, application: Application, state: BotState, settings: Settings) -> None:
        # The Application (not just its bot): the dead-weight broadcast writes the token-keyed stash
        # into each target chat's ``chat_data`` (D146), reached via ``application.chat_data`` — the
        # same per-chat dict the handlers resolve those taps against.
        self._application = application
        self.bot = application.bot
        self.state = state
        self.settings = settings
        # R3 / D142: per-env serialization + a per-env high-water mark of the last rendered
        # envelope time. The controller's surface-② is at-least-once and *unordered* and the sink
        # renders each event in its own background task, so two events for one env can race; these
        # impose an ordered, at-most-latest display *at the edge*, per env, without serializing
        # unrelated envs against one another. Both are keyed on env_id and live for the process
        # (disposable like the rest of BotState — the bot reconciles from the controller). They are
        # deliberately NOT dropped on ``deleted``: the mark is a timestamp, so a genuinely new env
        # (env ids carry a fresh random suffix, never reused) always has a newer time and is never
        # blocked, while dropping it would let a stale post-``deleted`` event re-render — the exact
        # out-of-order this fixes.
        self._env_locks: dict[str, asyncio.Lock] = {}
        self._last_rendered: dict[str, datetime] = {}

    async def handle_event(self, envelope: EventEnvelope) -> None:
        """Render one surface-② event. ``agent.notification`` is a standalone broadcast handled
        outside R3's ordering (R2 governs its degraded delivery); every lifecycle event renders
        through the per-env serialized, ordered path (R3 / D142)."""
        if envelope.type == EventType.agent_notification:
            data = envelope.data
            message = data.message if isinstance(data, AgentNotificationData) else ""
            name = data.name if isinstance(data, AgentNotificationData) else None
            label = render.display_label_or(name, envelope.env_id)
            await self._broadcast_notification(envelope.env_id, label, message)
            return
        # R3 / D142: serialize the tracked env-detail edit path per env and drop an event that is
        # stale by envelope time. The stale compare and the render share one critical section, so
        # two concurrent tasks can never both pass the check before either renders. Different envs
        # take different locks and still render concurrently.
        lock = self._env_locks.get(envelope.env_id)
        if lock is None:
            lock = self._env_locks[envelope.env_id] = asyncio.Lock()
        async with lock:
            last = self._last_rendered.get(envelope.env_id)
            if last is not None and envelope.time < last:
                logger.info(
                    "dropping stale event %s (%s) for env %s: time %s < last-rendered %s",
                    envelope.id,
                    envelope.type,
                    envelope.env_id,
                    envelope.time,
                    last,
                )
                return
            self._last_rendered[envelope.env_id] = envelope.time
            await self._render_lifecycle(envelope)

    async def _render_lifecycle(self, envelope: EventEnvelope) -> None:
        """Render one ordered lifecycle event — the terminal ``deleted`` line, or the env-detail
        edit/broadcast plus the ``started`` dead-weight notification. Always called inside the
        per-env lock, so it is the serialized critical section for an env."""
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
            await self._broadcast_deadweight(env)

    async def _render_event(
        self, env_id: str, rendered: RenderedMessage, *, broadcast: bool, silent: bool = False
    ) -> None:
        """Edit the env's tracked message(s) in place, or — when ``broadcast`` and nothing is
        tracked — post a fresh broadcast to every allow-listed chat. ``silent`` applies only to
        the fresh broadcast (BT-07): a routine lifecycle broadcast is silent, an
        ``environment.error`` is loud. Edits inherently never notify, so ``silent`` is ignored on
        the edit path. ``silent`` stays an opaque bool here — the EventType→loudness decision is
        made in :meth:`_render_lifecycle`, keeping this method ignorant of event types."""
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

    async def _broadcast_notification(self, env_id: str, label: str, message: str) -> None:
        """Broadcast an ``agent.notification`` fresh to every allow-listed chat (R2). The agent's
        text is sent **verbatim** first so valid Telegram HTML from the agent renders (the
        contract's pass-through); on a Telegram ``BadRequest`` — malformed markup or an
        over-length body — the message is re-sent HTML-escaped as plain text, clamped to the
        notification budget, so a broken ping arrives *degraded* rather than being lost. Per-chat
        error isolation matches the lifecycle broadcast — one chat failing never blocks the rest —
        and the degrade is per chat: a chat that took the verbatim send never sees the fallback."""
        verbatim = render.agent_notification(env_id, label, message)
        for chat_id in self.settings.allowed_chat_ids:
            try:
                await send_or_edit(self.bot, chat_id, verbatim)
            except BadRequest:
                # Malformed or over-length markup — re-send the escaped, clamped fallback so the
                # notification still arrives.
                try:
                    await send_or_edit(
                        self.bot,
                        chat_id,
                        render.agent_notification_degraded(env_id, label, message),
                    )
                except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                    logger.warning(
                        "failed to post degraded notification to chat %s", chat_id, exc_info=True
                    )
            except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                logger.warning("failed to post notification to chat %s", chat_id, exc_info=True)

    async def _broadcast_deadweight(self, env) -> None:
        """Post the dead-weight-copies notification (slice 058) *fresh + untracked* to every
        allow-listed chat AND stash ``(env_id, label, copies)`` under the env's token in that chat's
        ``chat_data`` (D146). The notification's Delete controls carry only ``<envtok>:<index>`` —
        the env id and the unbounded on-disk location are both out of the ≤64-byte callback_data —
        so a Delete tap resolves the copy the operator saw against this stash, exactly as the
        in-place cleanup / « Back re-renders (``handlers.py``) re-stash it. Reuses ``send_or_edit``
        fresh-send with the same per-chat error isolation as the lifecycle broadcast, never
        consulting or updating the env's tracked detail snapshot; the stash is written only after a
        successful send (a bot-rendered message is already escaped + budgeted, so no degrade path —
        ``agent.notification`` takes its own degrade-aware :meth:`_broadcast_notification`)."""
        rendered = render.deadweight_notification(env)
        token = render.envtok(env.env_id)
        value = (env.env_id, render.display_label(env), env.dead_weight_copies)
        for chat_id in self.settings.allowed_chat_ids:
            try:
                await send_or_edit(self.bot, chat_id, rendered)
                _stash_put(self._application.chat_data[chat_id], _DEADWEIGHT_STASH, token, value)
            except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                logger.warning("failed to post notification to chat %s", chat_id, exc_info=True)

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> None:
        try:
            await send_or_edit(self.bot, chat_id, rendered, message_id)
        except Exception:  # noqa: BLE001 — message may be gone/old; reconcile handles drift
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
