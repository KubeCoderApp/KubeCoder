"""Rendering the controller's pushed environment state to Telegram.

This is **not** a Telegram handler — it is driven by the fleet subscription
(:mod:`kubecoder_bot.stream`), which hands each frame it reads to one of the seven entry points
below: ``state`` to :meth:`EventRenderer.handle_state`, ``gone`` to
:meth:`EventRenderer.handle_gone`, ``sessions`` to :meth:`EventRenderer.handle_sessions`,
``notification`` to :meth:`EventRenderer.handle_notification`, ``enrollment`` to
:meth:`EventRenderer.handle_enrollment`, and ``timer`` / ``timer-gone`` to
:meth:`EventRenderer.handle_timer` / :meth:`EventRenderer.handle_timer_gone` — the three kinds
that name no env. The env-keyed kinds edit that env's tracked message(s) in place, or broadcast a
fresh message to the allow-listed chats for an env the bot hasn't rendered yet (created
out-of-band, or seen post-restart) — R4/R7. A state frame carries the whole environment and is
idempotent, so a redelivered one renders the same card and there is nothing to de-duplicate.

An env's **session screens** are edited into that same tracked message, so a ``state`` frame
skips a message showing one rather than replacing the operator's screen with the env card; the
``sessions`` frame is what moves those screens, re-rendering every open Sessions list and Headless
screen from the set it carries.

What a frame *means* is decided here, not upstream: the controller pushes an environment's
projection, and :class:`~kubecoder_bot.fleet.FleetView` — seeded by :meth:`EventRenderer.seed` on
every connect and advanced by every change the bot observes — says which word heads the card and
which standalone messages fire. Nothing on the wire carries a display word, a name for a departed
env or a name for a notification's env: the fleet the bot holds is where all three come from.

The seed is the one entry point no frame drives, and on a reconnect it renders too: the changes it
adopts happened while no subscriber was reading, so it converges the screen onto them — silently
and by edit alone — rather than leaving the fleet before the drop on display.

Every rendered change also re-renders the env list a chat is showing, as the list it shows and
from the fleet the bot holds, which is what makes that list live rather than a snapshot of the
moment it was asked for. The Timers screens follow the timer channel the same way, off the timers
the bot holds.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from telegram.error import BadRequest
from telegram.ext import Application

from kubecoder_contracts import (
    AgentNotification,
    Environment,
    EnvironmentSessions,
    PendingClientEnrollment,
    Timer,
)

from . import render
from .config import Settings
from .controller_client import ControllerClient
from .fleet import FAILED_WORD, FleetView
from .messaging import send_or_edit
from .render import EnvList, RenderedMessage
from .sessions import SessionSets, render_headless, render_sessions
from .stash import WORKFLOW_INTERRUPTED
from .state import BotState, SessionScreen, TimerClaim, TimerScreen
from .timers import TimerSet, render_timer_list

logger = logging.getLogger(__name__)

# One message's render of an env, given the env list that message's card returns to.
CardRender = Callable[[EnvList], RenderedMessage]


def _card(env: Environment, header_word: str | None = None) -> CardRender:
    return lambda origin: render.env_detail(env, header_word=header_word, origin=origin)


class EventRenderer:
    """Renders the controller's pushed env state to Telegram, given the PTB ``bot``, the
    bot-global state and the controller client — the client is what seeds the fleet this holds
    (:meth:`seed`), since a frame carries one env while the decisions taken here are made against
    all of them.

    The seven entry points are driven from the subscription's single task, one frame at a time and
    in arrival order: that is why nothing here serializes per env. The concurrency that remains is
    a Telegram handler rendering beside them — a separate task — which is what
    ``BotState.list_lock`` covers."""

    def __init__(
        self,
        application: Application,
        state: BotState,
        settings: Settings,
        controller: ControllerClient,
        sessions: SessionSets,
        timers: TimerSet,
    ) -> None:
        self.bot = application.bot
        # The Application itself, for the per-chat ``chat_data`` a re-rendered Sessions list
        # re-stashes its rows into (D146) — the same dict a handler reaches as
        # ``context.chat_data``.
        self._application = application
        self.state = state
        self.settings = settings
        self.controller = controller
        self._sessions = sessions
        self._timers = timers
        self._fleet = FleetView()

    async def seed(self) -> None:
        """Adopt the fleet as it stands, before any frame on this connection is read, and converge
        what the bot is showing onto what was adopted.

        This is the baseline every later decision is taken against, and it is a *fetch*: the bot
        keeps no durable last-rendered store, so a restart — and every reconnect — re-reads the
        fleet rather than remembering it. The subscriber runs it on each connect, with the stream
        already open, and renders nothing until it has returned: announcing against an empty
        baseline would call the whole fleet new.

        The changes a reconnect adopts rode frames no subscriber was there to read, so adopting
        them is not enough — every one of them has a screen owed to it. An env that vanished while
        the bot was away takes the departure the stream would have delivered, through
        :meth:`handle_gone` itself; every env the fetch projected re-renders its tracked card,
        while a degraded env the seed retained stands untouched (the fetch carries no newer state
        to render it from); and every chat's env list re-renders from the adopted fleet. Without
        that, a chat keeps a departed env's row, a status that moved while the bot was away, and a
        tracked card for an env the fleet no longer holds, until an unrelated env produces a frame.

        All of it is silent and EDIT-ONLY, which is what keeps the seed's own silence
        (:meth:`~kubecoder_bot.fleet.FleetView.seed`) intact: nothing here is observed, so no card
        takes an arrival word and no path broadcasts. The process's first connect therefore renders
        nothing at all — nothing is tracked and no chat is showing a list. The re-render is
        unconditional rather than change-aware: Telegram answers an identical edit "message is not
        modified", which :func:`~kubecoder_bot.messaging.send_or_edit` swallows.

        The held timers are dropped here rather than fetched: the stream seeds them itself, as one
        ``timer`` frame each after this returns, and :meth:`handle_timer` adopts each of those as a
        first sighting — silently (:meth:`~kubecoder_bot.timers.TimerSet.clear`). The Timers
        screens follow the drop at once — every list empties, every detail becomes the list — and
        each seed frame refills them: the seed carries no end marker, so nothing tells a timer
        deleted while the stream was down from one whose frame has yet to arrive."""
        self._timers.clear()
        await self._refresh_timer_screens(None)
        fleet = await self.controller.list_environments()
        envs, degraded = fleet.items, set(fleet.unprojectable)
        # Departures BEFORE the fleet is replaced: the deleted line's label and repo are read from
        # the env the bot still holds. A degraded env — present on the share, projection faulted —
        # is subtracted: it is absent from ``items`` without having departed, and a departure it
        # takes here is terminal, since nothing later corrects a deleted line.
        departed = (
            {held.env_id for held in self._fleet.environments()}
            - {env.env_id for env in envs}
            - degraded
        )
        for env_id in departed:
            await self.handle_gone(env_id)
        # A degraded env the bot holds survives the adopt untouched and re-renders nothing: its
        # card, its screens and its row stay exactly as they stand, because the fetch carries no
        # newer state to render them from.
        self._fleet.seed(envs, retain=degraded)
        for env in envs:
            await self._render_frame(env.env_id, _card(env), broadcast=False)
        await self._refresh_env_list()

    async def handle_state(self, env: Environment) -> None:
        """Render one ``state`` frame: fold the projection into the fleet the bot holds, render the
        env's card with the word the observation earned, fire the standalone messages it fires, and
        refresh the env list a chat is showing."""
        # One observed change, one card: a change carrying both a status flip and a restart heads
        # the single card with one word rather than racing two renders against each other.
        observed = self._fleet.observe(env)
        await self._render_frame(
            env.env_id,
            _card(env, observed.header_word),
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
        await self._refresh_env_list()

    async def handle_gone(self, env_id: str) -> None:
        """Render one ``gone`` frame: the terminal deleted line on whatever the env's card was, then
        drop the env from the tracking and from the fleet.

        The frame carries the env id and nothing else, so the label and the repo come from the env
        the bot holds — read here, BEFORE :meth:`~kubecoder_bot.fleet.FleetView.forget` drops it. A
        departure for an env the bot never held renders nothing anyway: there is no card to edit and
        this line never broadcasts."""
        env = self._fleet.environment(env_id)
        label = render.display_label_or(env.name if env else None, env_id)
        repo = env.repo if env else ""
        # Released BEFORE the render: a departed env's session screens are dead, so the departure
        # line belongs on them like on any of its other messages.
        self.state.untrack_session_screens(env_id)
        departed = render.deleted(env_id, label, repo)
        await self._render_frame(env_id, lambda _origin: departed, broadcast=False)
        self.state.untrack_env(env_id)
        self._fleet.forget(env_id)
        self._sessions.forget(env_id)
        await self._refresh_env_list()

    async def handle_sessions(self, frame: EnvironmentSessions) -> None:
        """Render one ``sessions`` frame: adopt the env's whole session set, then re-render every
        Sessions list and Headless screen open on it, so a session that appeared, ended or was
        retitled reaches the operator with no press — and so does the ``Headless (n)`` count, which
        the list carries.

        Each screen renders its own half of the set through its own render-and-stash function, so
        the arm taken here is what decides which half a message shows and which stash its rows
        index. The re-render re-stashes the list it just rendered, in the same act — a row
        addresses its session by index into the list on screen, so a re-render that left the old
        stash standing would let a tap resolve a row the operator never saw (D146). That re-stash
        reaches only the message it re-rendered, because the slot is scoped to the message
        (:func:`kubecoder_bot.stash.screen_token`).

        The env's other session screens — the detail, its stop confirm, the launch-folder picker —
        are deliberately left alone: each renders from what a list stashed, and moving one under
        the operator is exactly the hazard the stash exists to close. Nothing on the env card
        carries the set, so no other message moves and the env list is untouched."""
        self._sessions.observe(frame.env_id, frame.sessions)
        renderers = {
            SessionScreen.listing: render_sessions,
            SessionScreen.headless: render_headless,
        }
        for chat_id, message_id, screen in self.state.session_screens(frame.env_id):
            render_screen = renderers.get(screen)
            if render_screen is None:
                continue
            chat_data = self._application.chat_data[chat_id]
            rendered = render_screen(chat_data, message_id, frame.env_id, frame.sessions)
            await self._edit_safe(chat_id, message_id, rendered)

    async def handle_notification(self, note: AgentNotification) -> None:
        """Render one ``notification`` frame — an agent's message to a human, broadcast standalone
        to every allow-listed chat. It changes no env state, so it leaves the env list alone; its
        display label comes from the env the bot holds, since the frame carries only the fact."""
        env = self._fleet.environment(note.env_id)
        label = render.display_label_or(env.name if env else None, note.env_id)
        await self._broadcast_notification(note.env_id, label, note.message)

    async def handle_enrollment(self, request: PendingClientEnrollment) -> None:
        """Render one ``enrollment`` frame — a machine holding no credential asking to be enrolled
        — as the operator's approve/deny prompt, broadcast standalone to every allow-listed chat
        (187, R4 step 3).

        The one frame kind that names no env: it touches neither the fleet nor the env list, and
        the prompt is deliberately UNTRACKED, like the issues and restart broadcasts — an
        enrollment prompt is not an env card and must never be adopted as one.

        The controller re-announces every still-pending request on each connect, so a reconnect
        posts a **fresh** prompt for a request already on screen and a request answered between
        the publish and a slow drain is announced too. Both are by design: every copy of the prompt
        addresses the same request id, and whichever is answered second is told the request is
        closed."""
        await self._broadcast_fresh(render.enrollment_prompt(request))

    async def handle_timer(self, timer: Timer) -> None:
        """Render one ``timer`` frame: adopt the timer, re-render the Timers screens it moves, and
        broadcast standalone to every allow-listed chat a run the bot watched end in
        ``lastFailure`` — skipped or failed — and a forced stop of an environment on the timer's
        overflow lease that ended someone's sessions. A success, a run starting and a timer first
        seen here announce nothing (:meth:`~kubecoder_bot.timers.TimerSet.observe`).

        The messages name each environment by its visible name, read from the fleet the bot holds;
        one it does not hold is named by its env id."""
        news = self._timers.observe(timer)
        await self._refresh_timer_screens(timer.timer_id)
        if news.failure is not None:
            await self._broadcast_fresh(
                render.timer_failure_notification(timer, news.failure, self._fleet_labels())
            )
        if news.forced_stop is not None:
            await self._broadcast_fresh(
                render.timer_forced_stop_notification(timer, news.forced_stop, self._fleet_labels())
            )

    async def handle_timer_gone(self, timer_id: str) -> None:
        """Render one ``timer-gone`` frame: the timer is dropped from those the bot holds and from
        every Timers screen a chat is showing. It announces nothing, and one the bot does not hold
        is nothing to do."""
        if self._timers.timer(timer_id) is None:
            return
        self._timers.forget(timer_id)
        await self._refresh_timer_screens(timer_id)

    async def _refresh_timer_screens(self, timer_id: str | None) -> None:
        """Re-render every Timers screen a chat is showing that a change to ``timer_id`` moves —
        every list, and that timer's detail — or, for ``None``, every one. A list re-render
        re-stashes its rows in the same act (D146); a confirm names nothing a frame changes and is
        left alone. A detail or confirm whose timer the bot no longer holds becomes the list,
        claimed as one: the timer is gone from both."""
        now = datetime.now(UTC)
        for chat_id, message_id, claim in self.state.timer_screens():
            if claim.screen is not TimerScreen.listing:
                if timer_id is not None and claim.timer_id != timer_id:
                    continue
                timer = self._timers.timer(claim.timer_id)
                if timer is not None:
                    if claim.screen is TimerScreen.detail:
                        detail = render.timer_detail(
                            timer,
                            token=claim.token,
                            index=claim.index,
                            labels=self._fleet_labels(),
                            now=now,
                        )
                        await self._edit_safe(chat_id, message_id, detail)
                    continue
                self.state.track_timer_screen(chat_id, message_id, TimerClaim(TimerScreen.listing))
            chat_data = self._application.chat_data[chat_id]
            listing = render_timer_list(chat_data, message_id, self._timers.timers(), now=now)
            await self._edit_safe(chat_id, message_id, listing)

    def _fleet_labels(self) -> dict[str, str]:
        """Every held env's display label by env id — what a timer screen names an environment by.
        An env the bot does not hold is absent, and the render names it by its env id."""
        return {env.env_id: render.display_label(env) for env in self._fleet.environments()}

    async def _refresh_env_list(self) -> None:
        """Re-render every chat's tracked env-list message from the fleet the bot holds, each as the
        list it is showing, so that list follows both statuses and membership without the operator
        asking again — and without a controller round-trip per change. An env that stops or starts
        moves between the two lists by itself.

        The "is a list on screen?" test, the read and the edits all share ``BotState.list_lock``
        with every other writer of that message, which is what keeps a handler's own render — a
        separate task, resolving its own fleet by fetching — from leaving the list behind the fleet
        the stream holds. The test belongs INSIDE the lock, with the read and the edits: every
        writer resolves the fleet under the lock, so whichever goes second resolved later and its
        write lands last. A render tracks its message only after both of its awaits, so a chat can
        be unclaimed while a render is in flight; a frame that tested for a claim outside the lock
        would find none there, take no refresh, and let that render's older fleet land last with
        nothing scheduled to correct it. Waiting for the lock instead puts this refresh after it,
        on a fleet resolved later. Per-chat edit failures are isolated like the card path."""
        async with self.state.list_lock:
            held = self.state.list_messages()
            if not held:
                return
            envs = self._fleet.environments()
            lists = {view: render.env_list(envs, view=view) for _, _, view in held}
            for chat_id, message_id, view in held:
                await self._edit_safe(chat_id, message_id, lists[view])

    async def _render_frame(
        self, env_id: str, card: CardRender, *, broadcast: bool, silent: bool = False
    ) -> None:
        """Edit the env's tracked message(s) in place — skipping any that is showing one of the
        env's session screens — or, when ``broadcast`` and nothing is tracked, post a fresh
        broadcast to every allow-listed chat. Each tracked message renders ``card`` with the env
        list its own card returns to; a broadcast card came from no list and returns to the
        active one. ``silent`` applies only to
        the fresh broadcast (BT-07): a routine broadcast is silent, an env the bot watched arrive
        at ``error`` is loud. Edits inherently never notify, so ``silent`` is ignored on the edit
        path. ``silent`` stays an opaque bool here — the observation→loudness decision is made in
        :meth:`handle_state`, keeping this method ignorant of what was observed."""
        targets = self.state.messages_for(env_id)
        if targets:
            for chat_id, message_id in targets:
                # A message showing one of this env's session screens is the view the operator is
                # on: the card would replace it under them. It stays TRACKED, so the card lands
                # there again the moment the screen backs out — and so nothing here broadcasts a
                # second card just because the one tracked message is busy.
                if self.state.holds_session_screen(chat_id, message_id):
                    continue
                origin = self.state.card_origin(env_id, chat_id, message_id)
                await self._edit_safe(chat_id, message_id, card(origin))
        elif broadcast:
            # Env we've never rendered: announce it to every allow-listed chat and remember
            # the message for future edits.
            rendered = card(EnvList.active)
            for chat_id in self.settings.allowed_chat_ids:
                try:
                    message_id = await send_or_edit(
                        self.bot, chat_id, rendered, disable_notification=silent
                    )
                    self.state.track_message(env_id, chat_id, message_id, EnvList.active)
                    self._note_arrival(chat_id)
                except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                    logger.warning("failed to post event to chat %s", chat_id, exc_info=True)

    async def _broadcast_notification(self, env_id: str, label: str, message: str) -> None:
        """Broadcast one notification frame fresh to every allow-listed chat (R2). The agent's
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
                self._note_arrival(chat_id)
            except BadRequest:
                # Malformed or over-length markup — re-send the escaped, clamped fallback so the
                # notification still arrives.
                try:
                    await send_or_edit(
                        self.bot,
                        chat_id,
                        render.agent_notification_degraded(env_id, label, message),
                    )
                    self._note_arrival(chat_id)
                except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                    logger.warning(
                        "failed to post degraded notification to chat %s", chat_id, exc_info=True
                    )
            except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                logger.warning("failed to post notification to chat %s", chat_id, exc_info=True)

    async def _broadcast_fresh(self, rendered: RenderedMessage) -> None:
        """Post a standalone message *fresh + untracked* to every allow-listed chat — the path the
        issues notification (D165), the restart broadcast, the enrollment prompt (187) and the timer
        skip / failure message take.

        Untracked on purpose: the tracked card is ``BotState._env_messages``, and tracking one of
        these would re-point the env's later lifecycle edits at it and orphan the real detail card.

        Reuses ``send_or_edit``'s fresh send with the same per-chat error isolation as the
        lifecycle broadcast, never consulting or updating the env's tracked detail snapshot, and
        **loud** — a standalone message exists because the operator should see it now, where the
        card path is silent for everything but an env observed arriving at ``error``. A
        bot-rendered message is already escaped + budgeted, so there is no degrade path here — an
        agent notification takes its own degrade-aware :meth:`_broadcast_notification`."""
        for chat_id in self.settings.allowed_chat_ids:
            try:
                await send_or_edit(self.bot, chat_id, rendered)
                self._note_arrival(chat_id)
            except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                logger.warning("failed to post notification to chat %s", chat_id, exc_info=True)

    def _note_arrival(self, chat_id: int) -> None:
        """Raise the flag that says a message has APPEARED in ``chat_id`` — every fresh send this
        class makes, and only those. A create or rename waiting on typed input there is over from
        that moment (R5's interleaving rule): its prompt is no longer the bottom of the chat, so
        the next line the operator types is not an answer to it. The conversation reads and clears
        the flag (:mod:`kubecoder_bot.handlers`).

        :meth:`_edit_safe` deliberately does not call this: an in-place edit of a card already on
        screen leaves the flow's prompt exactly where it was, and every env state transition edits
        its tracked card — counting those would cancel a rename on background churn."""
        self._application.chat_data[chat_id][WORKFLOW_INTERRUPTED] = True

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> None:
        try:
            await send_or_edit(self.bot, chat_id, rendered, message_id)
        except Exception:  # noqa: BLE001 — message may be gone/old; reconcile handles drift
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
