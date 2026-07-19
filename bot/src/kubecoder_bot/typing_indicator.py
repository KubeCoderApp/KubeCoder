"""Telegram's typing chat action, held up for the whole of a long-running operator action.

A repo search can take ~15s and a session start takes a moment; with no sign the bot is working,
the operator reads the silence as a failure (slice 085 §3). Telegram's answer is
``sendChatAction`` — a *typing…* line in the chat header — and the Bot API pins two facts about it
that between them dictate this module's whole shape (quoted verbatim in PTB's own
``Bot.send_chat_action`` docstring, ``telegram/_bot.py``):

    "The status is set for **5 seconds or less** (**when a message arrives from your bot, Telegram
    clients clear its typing status**). Telegram only recommends using this method when a response
    from the bot will take a **noticeable** amount of time to arrive."

Three consequences, each of which is a design constraint here:

1. **It expires**, so one send covers only the first third of a fifteen-second call — hence the
   re-issue ticker at :data:`TYPING_INTERVAL_SECONDS`, just inside the 5s window.
2. **There is no way to take it down early.** The only things that clear it are the expiry and a
   *message* from the bot — and most flows here answer by **editing** the tapped card in place
   (``send_or_edit`` takes the ``edit_message_text`` branch when it has a ``message_id``), which is
   not a message arrival. So an action raised for a 200ms tap would sit in the header for the rest
   of the ~5s window with nothing running — the misleading-feedback class §3 exists to remove.
3. **A message the bot sends clears it.** The typed-input flows fresh-send a D173 placeholder
   ("Searching…" / "Renaming…") *before* their controller call, so an action raised before that
   placeholder is wiped by it within ~100ms, leaving no animation until the next tick.

**Hence the start delay** (:data:`TYPING_START_DELAY_SECONDS`): nothing is sent until the action
has already been running for that long. A fast action finishes first and raises **no** indicator at
all — which is exactly Telegram's own "noticeable amount of time" guidance, and which resolves (2)
and (3) together: a quick tap leaves nothing lingering, and the typed flows' placeholder has long
since gone out by the time the first action is sent, so there is nothing left to clear it. It also
means a tap's ``answerCallbackQuery`` — which dismisses the client-side button spinner — is no
longer held behind a chat-action round-trip.

**The seam is the handler entry point, not the controller call.** ``_controller(context)`` returns
a :class:`~kubecoder_bot.controller_client.ControllerClient` that holds neither the ``Bot`` nor a
``chat_id``, so the individual controller calls cannot be wrapped from inside it. Every function
PTB routes an update to already has both in hand and is the natural unit of "one operator action",
so :func:`with_typing` decorates those — one indicator per action, however many controller calls
sit behind it, and a call added later inherits it with no new wrap. The two chokepoints
(``on_callback``, which fans out to the whole ``_dispatch_callback`` verb table, and ``action_hub``)
cover most of the surface between them.

**Re-entrant.** Several entry points delegate to each other (``pick_repo`` → ``create_entry``,
``confirm_back`` → ``create_entry``, ``action_hub_abandon`` → ``action_hub``), so the decorator
would otherwise stack a second ticker inside the first. :data:`_ACTIVE` makes the outermost wrap the
only one that acts; the nested call passes straight through.

**What :data:`_ACTIVE` actually is — read this before trusting it.** It is a
:class:`~contextvars.ContextVar`, but with ``concurrent_updates`` unset (the configuration this
slice deliberately keeps) that buys **no** per-update isolation: PTB takes the
``else: await self.__process_update_wrapper(update)`` branch of ``Application.__update_fetcher``,
so every update is awaited inline in the one long-lived fetcher task and they all share a single
``contextvars.Context``. Per-update context isolation is what the *rejected* concurrent
configuration would have given. So this is effectively a **process-lifetime flag**, narrowed to one
operator action by exactly one thing: the ``finally`` that resets it.

That makes a wedge the failure mode to design against — a flag left set is silent, disables the
indicator for every later action for the life of the pod, and logs nothing. The wrapper therefore
brackets **everything** between the ``set()`` and the reset in one ``try``/``finally``, including
starting the ticker, so any exit whatsoever releases the flag. Note the hazard is *raising*, not
awaiting: an ordinary ``Exception`` from a non-awaiting statement placed above the ``try`` would
wedge it just as surely as a ``BaseException`` from an awaited one — so the rule is that the region
between the ``set()`` and the ``try`` stays **empty**, and as shipped it holds zero statements
(``ticker`` is pre-bound *above* the ``set()`` to keep it that way).

**Best-effort, never load-bearing** — the same posture as the callback-query ack: a
``sendChatAction`` failure is swallowed and logged at debug, because a cosmetic animation must
never abort the action the operator asked for.

The ticker is plain :mod:`asyncio` rather than a PTB job because the ``JobQueue`` is disabled
(``.job_queue(None)``). It is cancelled and reaped in a ``finally``, so it cannot outlive its call
on any path — return, ``ControllerError``, or an exception the last-resort error handler catches.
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

# How long an action must already have been running before the indicator is raised at all. Below
# this, nothing is sent: the answer beats the indicator, and raising one would only strand a
# *typing…* line in the header for the rest of Telegram's ~5s window (see the module docstring —
# there is no way to clear it early, and an edited card does not count as a message arrival). This
# is Telegram's own "noticeable amount of time" guidance, made concrete.
TYPING_START_DELAY_SECONDS = 0.75

# Telegram drops a chat action after ~5 seconds, so re-issue just inside that window: long enough
# to be a handful of sends across a 15-second search, short enough that the animation never gaps.
# Read inside the ticker loop (not captured at import) so a test can shorten it.
TYPING_INTERVAL_SECONDS = 4.0

# Set while an indicator is already owned by the action in progress, so a delegating entry point
# nested inside another does not stack a second ticker. NOT per-update-scoped — see the module
# docstring: with concurrent_updates unset this is a process-lifetime flag whose only narrowing is
# the wrapper's `finally`.
_ACTIVE: ContextVar[bool] = ContextVar("typing_indicator_active", default=False)


async def _send_typing(bot: Bot, chat_id: int) -> None:
    """Put the typing action up once. Best-effort: a transport slip, a rate limit, or a chat the
    bot can no longer write to must not abort the operator's action, so the failure is swallowed."""
    try:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
    except Exception:  # noqa: BLE001 — the indicator is cosmetic; a failure must never abort
        logger.debug("sending the typing chat action failed", exc_info=True)


async def _indicate(bot: Bot, chat_id: int) -> None:
    """Wait out the start delay, then keep the action up until cancelled. Everything this coroutine
    does is deliberately *after* a suspension point: a call that finishes inside the delay has its
    ticker cancelled before a single ``sendChatAction`` goes out, which is what makes "a fast action
    raises no indicator at all" structural rather than a threshold check."""
    await asyncio.sleep(TYPING_START_DELAY_SECONDS)
    while True:
        await _send_typing(bot, chat_id)
        await asyncio.sleep(TYPING_INTERVAL_SECONDS)


def with_typing(
    handler: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Raise the typing action once ``handler`` — a PTB handler taking ``(update, context, ...)`` —
    has been running for :data:`TYPING_START_DELAY_SECONDS`, and hold it up for the rest of the
    call. A handler that finishes inside the delay sends **nothing at all**; that is the point, not
    an optimisation (see the module docstring).

    The ticker is cancelled and reaped in a ``finally``, so nothing leaks and no animation is left
    running past its call. The handler's return value (a ``ConversationHandler`` state, or ``None``)
    and any exception it raises pass through untouched — the indicator neither swallows nor delays a
    refusal."""

    @functools.wraps(handler)
    async def wrapper(
        update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any
    ) -> Any:
        if _ACTIVE.get():  # a delegating entry point inside another one — one indicator, not two
            return await handler(update, context, *args, **kwargs)
        # The set() and its reset bracket EVERYTHING below via try/finally — deliberately, so the
        # flag's integrity is structural rather than a rule a later edit has to remember. _ACTIVE is
        # process-lifetime (see the module docstring), so anything that could raise between the
        # set() and the try would wedge it for the life of the pod: there is nothing between them,
        # not even the ticker's creation, and `ticker` is pre-bound ABOVE the set() so that stays
        # true. The pre-binding also lets the finally tell "never started" from "started" rather
        # than masking a raise from create_task with an UnboundLocalError.
        ticker: asyncio.Task | None = None
        token = _ACTIVE.set(True)
        try:
            ticker = asyncio.create_task(_indicate(context.bot, update.effective_chat.id))
            return await handler(update, context, *args, **kwargs)
        finally:
            _ACTIVE.reset(token)
            if ticker is not None:
                ticker.cancel()
                # Reaped, not just cancelled, so no "Task was destroyed but it is pending" escapes.
                # This suppress would also absorb a CancelledError aimed at the *enclosing* task,
                # but PTB never delivers one here: Application.stop() retires the update fetcher by
                # enqueuing _STOP_SIGNAL and awaiting the task, it does not cancel it.
                with suppress(asyncio.CancelledError):
                    await ticker

    return wrapper
