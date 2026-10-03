"""Rendering the controller's pushed environment state to Telegram.

This is **not** a Telegram handler — it is driven by the fleet subscription
(:mod:`kubecoder_bot.stream`), which hands each frame it reads to one of the seven entry points
below: ``state`` to :meth:`EventRenderer.handle_state`, ``gone`` to
:meth:`EventRenderer.handle_gone`, ``sessions`` to :meth:`EventRenderer.handle_sessions`,
``notification`` to :meth:`EventRenderer.handle_notification`, ``enrollment`` to
:meth:`EventRenderer.handle_enrollment`, and ``timer`` / ``timer-gone`` to
:meth:`EventRenderer.handle_timer` / :meth:`EventRenderer.handle_timer_gone` — the three kinds
that name no env. The env-keyed kinds edit that env's tracked message(s) in place; an env the bot
has no message for renders nowhere. A state frame carries the whole environment and is
idempotent, so a redelivered one renders the same card and there is nothing to de-duplicate.

What needs the operator's attention is an **alert**: sent fresh and loud to every alerts chat
(``Settings.alert_chat_ids``), untracked, and never to a chat that is only a UI chat. The frames
alert on an env arriving at ``error``, an involuntary restart, a repo cleanup pending on arrival
at running, an agent notification, an enrollment request, a timer run that failed or was skipped,
and a timer's forced stop that ended sessions. Nothing else a frame does sends a message.

An env's **session screens** are edited into that same tracked message, so a ``state`` frame
skips a message showing one rather than replacing the operator's screen with the env card; the
``sessions`` frame is what moves those screens, re-rendering every open Sessions list and Headless
screen from the set it carries.

What a frame *means* is decided here, not upstream: the controller pushes an environment's
projection, and :class:`~kubecoder_bot.fleet.FleetView` — seeded by :meth:`EventRenderer.seed` on
every connect and advanced by every change the bot observes — says which alerts fire. Nothing on
the wire carries a name for a departed env or a name for a notification's env: the fleet the bot
holds is where both come from.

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
from .fleet import FleetView
from .messaging import send_alert, send_or_edit
from .render import EnvList, RenderedMessage
from .sessions import SessionSets, render_headless, render_sessions
from .state import BotState, SessionScreen, TimerClaim, TimerScreen
from .timers import TimerSet, render_timer_list

logger = logging.getLogger(__name__)

# One message's render of an env, given the env list that message's card returns to.
CardRender = Callable[[EnvList], RenderedMessage]


def _card(env: Environment) -> CardRender:
    return lambda origin: render.env_detail(env, origin=origin)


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
        # The enrollment request ids whose prompt reached at least one alerts chat, for the life of
        # the process: the controller re-announces every pending request on each connect.
        self._announced: set[str] = set()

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

        All of it is EDIT-ONLY, which is what keeps the seed's own silence
        (:meth:`~kubecoder_bot.fleet.FleetView.seed`) intact: nothing here is observed, so nothing
        alerts and nothing is sent. The process's first connect therefore renders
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
            await self._render_frame(env.env_id, _card(env))
        await self._refresh_env_list()

    async def handle_state(self, env: Environment) -> None:
        """Render one ``state`` frame: fold the projection into the fleet the bot holds, edit the
        env's card, send the alerts the observation fires, and refresh the env list a chat is
        showing."""
        observed = self._fleet.observe(env)
        await self._render_frame(env.env_id, _card(env))
        if observed.failed:
            await self._alert(render.env_failed_notification(env))
        # A pending repo cleanup surfaces when the bot watches an env ARRIVE at running (slice 058,
        # C1; trigger preserved by D165's A2a) — one alert per arrival, carrying the env's issues
        # and the one Clean up control. Nothing pending → no alert.
        if observed.cleanup_notice:
            await self._alert(render.issues_notification(env))
        # Every restart the bot alerts on reports a reason — that is the alert's gate.
        if observed.restarted:
            await self._alert(render.restart_notification(env))
        await self._refresh_env_list()

    async def handle_gone(self, env_id: str) -> None:
        """Render one ``gone`` frame: the terminal deleted line on whatever the env's card was, then
        drop the env from the tracking and from the fleet.

        The frame carries the env id and nothing else, so the label and the repo come from the env
        the bot holds — read here, BEFORE :meth:`~kubecoder_bot.fleet.FleetView.forget` drops it. A
        departure for an env the bot never held renders nothing anyway: there is no card to edit."""
        env = self._fleet.environment(env_id)
        label = render.display_label_or(env.name if env else None, env_id)
        repo = env.repo if env else ""
        # Released BEFORE the render: a departed env's session screens are dead, so the departure
        # line belongs on them like on any of its other messages.
        self.state.untrack_session_screens(env_id)
        departed = render.deleted(env_id, label, repo)
        await self._render_frame(env_id, lambda _origin: departed)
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
        """Render one ``notification`` frame — an agent's message to a human — as an alert. It
        changes no env state, so it leaves the env list alone; its display label comes from the env
        the bot holds, since the frame carries only the fact.

        The agent's text is sent **verbatim** first so valid Telegram HTML from the agent renders
        (the contract's pass-through); a chat whose Telegram refuses it with a ``BadRequest`` —
        malformed markup or an over-length body — is sent it HTML-escaped and clamped, so a broken
        ping arrives *degraded* rather than being lost (R2)."""
        env = self._fleet.environment(note.env_id)
        label = render.display_label_or(env.name if env else None, note.env_id)
        await self._alert(
            render.agent_notification(label, note.message),
            degraded=render.agent_notification_degraded(label, note.message),
        )

    async def handle_enrollment(self, request: PendingClientEnrollment) -> None:
        """Render one ``enrollment`` frame — a machine holding no credential asking to be enrolled
        — as the operator's approve/deny prompt, an alert (187, R4 step 3). It touches neither the
        fleet nor the env list.

        A request id is announced once for the life of the process: the controller re-announces
        every still-pending request on each connect, and a re-announcement of one already announced
        posts nothing. An id counts as announced only once its prompt reached at least one alerts
        chat, so a prompt that reached none is posted on the next re-announcement. A request
        answered between the publish and a slow drain is announced too: every copy of the prompt
        addresses the same request id, and whichever is answered second is told the request is
        closed."""
        if request.request_id in self._announced:
            return
        if await self._alert(render.enrollment_prompt(request)):
            self._announced.add(request.request_id)

    async def handle_timer(self, timer: Timer) -> None:
        """Render one ``timer`` frame: adopt the timer, re-render the Timers screens it moves, and
        alert on a run the bot watched end in ``lastFailure`` — skipped or failed — and on a forced
        stop of an environment on the timer's overflow lease that ended someone's sessions. A
        success, a run starting and a timer first seen here alert nothing
        (:meth:`~kubecoder_bot.timers.TimerSet.observe`).

        The alerts name each environment by its visible name, read from the fleet the bot holds;
        one it does not hold is named by its env id."""
        news = self._timers.observe(timer)
        await self._refresh_timer_screens(timer.timer_id)
        if news.failure is not None:
            await self._alert(
                render.timer_failure_notification(timer, news.failure, self._fleet_labels())
            )
        if news.forced_stop is not None:
            await self._alert(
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

    async def _render_frame(self, env_id: str, card: CardRender) -> None:
        """Edit the env's tracked message(s) in place, skipping any that is showing one of the
        env's session screens. Each tracked message renders ``card`` with the env list its own card
        returns to. An env tracked nowhere renders nowhere."""
        for chat_id, message_id in self.state.messages_for(env_id):
            # A message showing one of this env's session screens is the view the operator is on:
            # the card would replace it under them. It stays TRACKED, so the card lands there again
            # the moment the screen backs out.
            if self.state.holds_session_screen(chat_id, message_id):
                continue
            origin = self.state.card_origin(env_id, chat_id, message_id)
            await self._edit_safe(chat_id, message_id, card(origin))

    async def _alert(
        self, rendered: RenderedMessage, *, degraded: RenderedMessage | None = None
    ) -> int:
        """Send an alert to every alerts chat (:func:`~kubecoder_bot.messaging.send_alert`), and
        say how many it reached."""
        return await send_alert(self.bot, self.settings.alert_chat_ids, rendered, degraded=degraded)

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> None:
        try:
            await send_or_edit(self.bot, chat_id, rendered, message_id)
        except Exception:  # noqa: BLE001 — message may be gone/old; reconcile handles drift
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
