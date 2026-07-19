"""Telegram's typing chat action, held up for the whole of a long-running operator action.

A repo search can take ~15s and a session start takes a moment; with no sign the bot is working,
the operator reads the silence as a failure (slice 085 §3). Telegram's answer is
``sendChatAction`` — a *typing…* line in the chat header — but the Bot API gives that action a
documented lifetime of ~5s, so a single send covers only the first third of a fifteen-second call.
This module re-issues it for the whole call and stops the instant the call finishes.

**The seam is the handler entry point, not the controller call.** ``_controller(context)`` returns
a :class:`~kubecoder_bot.controller_client.ControllerClient` that holds neither the ``Bot`` nor a
``chat_id``, so the individual controller calls cannot be wrapped from inside it. Every function
PTB routes an update to already has both in hand and is the natural unit of "one operator action",
so :func:`with_typing` decorates those — one indicator per action, however many controller calls
sit behind it, and a call added later inherits it with no new wrap. The two chokepoints
(``on_callback``, which fans out to the whole ``_dispatch_callback`` verb table, and ``action_hub``)
cover most of the surface between them.

**Re-entrant by design.** Several entry points delegate to each other (``pick_repo`` →
``create_entry``, ``confirm_back`` → ``create_entry``, ``action_hub_abandon`` → ``action_hub``), so
the decorator would otherwise stack a second ticker inside the first. A
:class:`~contextvars.ContextVar` makes the outermost wrap the only one that acts: the nested call
passes straight through. PTB processes updates sequentially (``concurrent_updates`` is unset in
:func:`~kubecoder_bot.context.build_application`, and this slice deliberately does not change that
— enabling it would break the ordering the conversation state, the ``chat_data`` stashes (D146) and
the per-env event serialization rely on), and each update is processed in one task, so the
variable's scope is exactly one operator action. Sequential processing is also *why* the indicator
matters: a second update cannot be processed while a 15-second search runs. On a tapped action —
which gets no placeholder (D173) — the animation is the only feedback there is.

**Best-effort, never load-bearing** — the same posture as the callback-query ack: a
``sendChatAction`` failure is swallowed and logged at debug, because a cosmetic animation must
never abort the action the operator asked for.

The ticker is plain :mod:`asyncio` rather than a PTB job because the ``JobQueue`` is disabled
(``.job_queue(None)``). It is cancelled in a ``finally``, so it cannot outlive its call on any
path — return, ``ControllerError``, or an exception the last-resort error handler catches.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from typing import Any

from telegram import Bot, Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

# Telegram drops a chat action after ~5 seconds, so re-issue just inside that window: long enough
# to be a handful of sends across a 15-second search, short enough that the animation never gaps.
# Read inside the ticker loop (not captured at import) so a test can shorten it.
TYPING_INTERVAL_SECONDS = 4.0

# True while an indicator is already up for the update being processed — see the module docstring's
# re-entrancy note. Scoped to the task processing one update, so it is never shared between chats.
_ACTIVE: ContextVar[bool] = ContextVar("typing_indicator_active", default=False)


async def _send_typing(bot: Bot, chat_id: int) -> None:
    """Put the typing action up once. Best-effort: a transport slip, a rate limit, or a chat the
    bot can no longer write to must not abort the operator's action, so the failure is swallowed."""
    try:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
    except Exception:  # noqa: BLE001 — the indicator is cosmetic; a failure must never abort
        logger.debug("sending the typing chat action failed", exc_info=True)


async def _reissue(bot: Bot, chat_id: int) -> None:
    """Keep the action up until cancelled. Sleeps *first*: the caller has already sent the opening
    action, and a fast call must not pay for a second one."""
    while True:
        await asyncio.sleep(TYPING_INTERVAL_SECONDS)
        await _send_typing(bot, chat_id)


def with_typing(
    handler: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Show the typing action for the whole of ``handler``, which must be a PTB handler taking
    ``(update, context, ...)``.

    The opening action is **awaited before** the handler runs, so it is already up when the first
    controller call is made rather than racing it. The re-issue ticker then runs alongside the
    handler and is cancelled in a ``finally``, so nothing leaks and no animation outlives its call.
    The handler's return value (a ``ConversationHandler`` state, or ``None``) and any exception it
    raises pass through untouched — the indicator neither swallows nor delays a refusal."""

    @functools.wraps(handler)
    async def wrapper(
        update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any
    ) -> Any:
        if _ACTIVE.get():  # a delegating entry point inside another one — one indicator, not two
            return await handler(update, context, *args, **kwargs)
        chat_id = update.effective_chat.id
        token = _ACTIVE.set(True)
        await _send_typing(context.bot, chat_id)
        ticker = asyncio.create_task(_reissue(context.bot, chat_id))
        try:
            return await handler(update, context, *args, **kwargs)
        finally:
            _ACTIVE.reset(token)
            ticker.cancel()
            with suppress(asyncio.CancelledError):
                await ticker

    return wrapper
