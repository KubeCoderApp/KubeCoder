"""Rendering the controller's pushed environment state to Telegram.

This is **not** a Telegram handler — it's driven by the ``/callbacks`` sink's background
task (see :mod:`kubecoder_bot.app`). It edits the env's tracked message(s) in place, or
broadcasts a fresh message to the allow-listed chats for an env it hasn't rendered yet
(created out-of-band, or seen post-restart) — R4/R7. De-duplication by event ``id`` happens
at the sink (D025), so by the time we render an event it is new.

What a delivery *means* is decided here, not upstream: the controller pushes an environment's
projection, and :class:`~kubecoder_bot.fleet.FleetView` — seeded by :meth:`EventRenderer.seed`
at startup and advanced by every change the bot observes — says which word heads the card and
which standalone messages fire. Nothing on the wire carries a display word.

Every rendered change also re-renders the fleet-wide env list a chat is showing, from the fleet
the bot holds, which is what makes that list live rather than a snapshot of the moment it was
asked for.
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
from .controller_client import ControllerClient
from .fleet import FAILED_WORD, FleetView
from .messaging import send_or_edit
from .render import RenderedMessage
from .state import BotState

logger = logging.getLogger(__name__)


class EventRenderer:
    """Renders the controller's pushed env state to Telegram, given the PTB ``bot``, the
    bot-global state and the controller client — the client is what seeds the fleet this holds
    (:meth:`seed`), since a delivery carries one env while the decisions taken here are made
    against all of them."""

    def __init__(
        self,
        application: Application,
        state: BotState,
        settings: Settings,
        controller: ControllerClient,
    ) -> None:
        self.bot = application.bot
        self.state = state
        self.settings = settings
        self.controller = controller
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
        self._fleet = FleetView()

    async def seed(self) -> None:
        """Adopt the fleet as it stands at startup, before anything can deliver a change to it.

        This is the baseline every later decision is taken against, and it is a *fetch*: the bot
        keeps no durable last-rendered store, so a restart re-reads the fleet rather than
        remembering it. A controller that will not answer fails the boot — announcing against an
        empty baseline would call the whole fleet new."""
        self._fleet.seed(await self.controller.list_environments())

    async def handle_event(self, envelope: EventEnvelope) -> None:
        """Render one surface-② event. ``agent.notification`` is a standalone broadcast handled
        outside R3's ordering (R2 governs its degraded delivery); every other type renders
        through the per-env serialized, ordered path (R3 / D142) and then refreshes the env list
        — a notification changes no env state, so it leaves the list alone."""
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
            await self._render_envelope(envelope)
        # Outside the per-env lock: the list is fleet-wide, so it takes the list lock instead, and
        # a dropped stale event needs no refresh — the newer event that superseded it took one.
        await self._refresh_env_list()

    async def _refresh_env_list(self) -> None:
        """Re-render every chat's tracked env-list message from the fleet the bot holds, so the
        list a chat is showing follows both statuses and membership without the operator asking
        again — and without a controller round-trip per change.

        The "is a list on screen?" test, the read and the edits all share ``BotState.list_lock``
        with every other writer of that message, which is what keeps a burst of changes for
        different envs — rendered concurrently by design — from leaving the list behind the fleet.
        The test belongs INSIDE the lock, with the read and the edits: every writer resolves the
        fleet under the lock, so whichever goes second resolved later and its write lands last. A
        render tracks its message only after both of its awaits, so a chat can be unclaimed while a
        render is in flight; a change that tested for a claim outside the lock would find none
        there, take no refresh, and let that render's older fleet land last with nothing scheduled
        to correct it. Waiting for the lock instead puts this refresh after it, on a fleet resolved
        later — the handler path still resolves its fleet by fetching. Per-chat edit failures are
        isolated like the card path."""
        async with self.state.list_lock:
            if not self.state.list_messages():
                return
            rendered = render.env_list(self._fleet.environments())
            for chat_id, message_id in self.state.list_messages():
                await self._edit_safe(chat_id, message_id, rendered)

    async def _render_envelope(self, envelope: EventEnvelope) -> None:
        """Render one ordered change for an env — the terminal ``deleted`` line, or ONE env-detail
        edit/broadcast plus the standalone broadcasts the observation fires. Always called inside
        the per-env lock, so it is the serialized critical section for an env."""
        if envelope.type == EventType.deleted:
            data = envelope.data
            repo = data.repo if isinstance(data, EnvironmentDeletedData) else ""
            name = data.name if isinstance(data, EnvironmentDeletedData) else None
            label = render.display_label_or(name, envelope.env_id)
            await self._render_event(
                envelope.env_id, render.deleted(envelope.env_id, label, repo), broadcast=False
            )
            self.state.untrack_env(envelope.env_id)
            self._fleet.forget(envelope.env_id)
            return
        env = envelope.data  # the whole Environment rides every non-deleted delivery
        # One observed change, one card: a change carrying both a status flip and a restart heads
        # the single card with one word rather than racing two renders against each other.
        observed = self._fleet.observe(env)
        rendered = render.env_detail(env, header_word=observed.header_word)
        await self._render_event(
            envelope.env_id,
            rendered,
            broadcast=True,
            silent=observed.header_word != FAILED_WORD,
        )
        # A pending repo cleanup surfaces when the bot watches an env ARRIVE at running (slice 058,
        # C1; trigger preserved by D165's A2a) — one notification per arrival, so the handler
        # /start response cannot double-fire it. It is a SECOND, standalone fresh broadcast —
        # distinct from the detail card edited above — carrying the env's issues and the one Clean
        # up control. Nothing pending → no notification.
        if observed.cleanup_notice:
            await self._broadcast_fresh(render.issues_notification(env))
        # An involuntary restart is a TRANSIENT fact: the card above says only that it happened and
        # keeps saying it until the next re-render, so the reason goes out as its own message, which
        # is gone from the operator's attention once read. Every restart the bot announces
        # broadcasts, and every one of them reports a reason — that is the announcement gate.
        if observed.restarted:
            await self._broadcast_fresh(render.restart_notification(env))

    async def _render_event(
        self, env_id: str, rendered: RenderedMessage, *, broadcast: bool, silent: bool = False
    ) -> None:
        """Edit the env's tracked message(s) in place, or — when ``broadcast`` and nothing is
        tracked — post a fresh broadcast to every allow-listed chat. ``silent`` applies only to
        the fresh broadcast (BT-07): a routine broadcast is silent, an env the bot watched arrive
        at ``error`` is loud. Edits inherently never notify, so ``silent`` is ignored on the edit
        path. ``silent`` stays an opaque bool here — the observation→loudness decision is made in
        :meth:`_render_envelope`, keeping this method ignorant of what was observed."""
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

    async def _broadcast_fresh(self, rendered: RenderedMessage) -> None:
        """Post a standalone message *fresh + untracked* to every allow-listed chat — the path both
        the issues notification (D165) and the restart broadcast take.

        Untracked on purpose: the tracked card is ``BotState._env_messages``, and tracking one of
        these would re-point the env's later lifecycle edits at it and orphan the real detail card.

        Reuses ``send_or_edit``'s fresh send with the same per-chat error isolation as the
        lifecycle broadcast, never consulting or updating the env's tracked detail snapshot, and
        **loud** — a standalone message exists because the operator should see it now, where the
        card path is silent for everything but ``environment.error``. A bot-rendered message is
        already escaped + budgeted, so there is no degrade path here — ``agent.notification`` takes
        its own degrade-aware :meth:`_broadcast_notification`."""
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
