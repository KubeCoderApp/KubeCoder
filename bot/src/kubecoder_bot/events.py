"""Rendering the controller's pushed environment state to Telegram.

This is **not** a Telegram handler — it is driven by the fleet subscription
(:mod:`kubecoder_bot.stream`), which hands each frame it reads to one of the seven entry points
below: ``state`` to :meth:`EventRenderer.handle_state`, ``gone`` to
:meth:`EventRenderer.handle_gone`, ``sessions`` to :meth:`EventRenderer.handle_sessions`,
``notification`` to :meth:`EventRenderer.handle_notification`, ``enrollment`` to
:meth:`EventRenderer.handle_enrollment`, and ``timer`` / ``timer-gone`` to
:meth:`EventRenderer.handle_timer` / :meth:`EventRenderer.handle_timer_gone`. A state frame carries
the whole environment and is idempotent, so a redelivered one renders the same card and there is
nothing to de-duplicate.

What needs the operator's attention is an **alert**: sent fresh and loud to every alerts chat
(``Settings.alert_chat_ids``), untracked, and never to a chat that is only a UI chat. The frames
alert on an env arriving at ``error``, an involuntary restart, a repo cleanup pending on arrival
at running, an agent notification, an enrollment request, a timer run that failed or was skipped,
and a timer's forced stop that ended sessions.

Everything else a frame does is a **repaint**: each frame folds into the state the bot
holds — the fleet, the session sets, the timers — and marks what it changed on every UI chat. The
chat's repaint then edits its live message (:mod:`kubecoder_bot.state`) when the live view depends
on a marked change, rendered from what the bot holds at that moment. A repaint never sends, and it
changes the view only to back out of one whose subject is gone: a screen of a departed env to the
env list its card came from, a session's detail or stop confirm to the list it came from once the
session left the set, and a timer's detail or delete confirm to the Timers list. Home, Capacity,
the Clients screens and the create flow follow no frames, and a lifecycle confirm is never
repainted.

Repaints are **deferred per chat**: a chat's live message is written by the stream at most once per
:data:`REPAINT_INTERVAL_SECONDS`, the changes marked meanwhile collapsing into one write of the
latest state. The frame's own dispatch never waits on that write, so a slow chat holds up neither
the frames after it, nor another chat's repaint, nor an alert.

What a frame *means* is decided here, not upstream: the controller pushes an environment's
projection, and :class:`~kubecoder_bot.fleet.FleetView` — seeded by :meth:`EventRenderer.seed` on
every connect and advanced by every change the bot observes — says which alerts fire. Nothing on
the wire carries a name for a notification's env: the fleet the bot holds is where it comes from.

The seed is the one entry point no frame drives, and on a reconnect it repaints too: the changes it
adopts happened while no subscriber was reading, so it converges the live messages onto them —
silently and by edit alone — rather than leaving the fleet before the drop on display.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from telegram.ext import Application

from kubecoder_contracts import (
    AgentNotification,
    Environment,
    EnvironmentSessions,
    PendingClientEnrollment,
    SessionMode,
    SessionView,
    Timer,
)

from . import render
from .config import Settings
from .controller_client import ControllerClient
from .fleet import FleetView
from .messaging import send_alert, send_or_edit
from .render import EnvList, RenderedMessage
from .sessions import SessionSets, render_headless, render_sessions
from .state import (
    BotState,
    Change,
    ChatLive,
    EnvListView,
    EnvScreen,
    EnvView,
    Feed,
    Live,
    TimerScreen,
    TimersView,
    View,
)
from .timers import TimerSet, render_timer_list

logger = logging.getLogger(__name__)

# The least time between two stream writes of one chat's live message.
REPAINT_INTERVAL_SECONDS = 1.0

# A repaint's outcome: what to write to the live message, and the view it then shows.
Paint = tuple[RenderedMessage, View]


def _changed(changes: set[Change], feed: Feed, subject: str | None = None) -> bool:
    """Whether ``changes`` moved ``subject`` on ``feed`` — or, for ``None``, anything on it."""
    return any(
        change.feed is feed and (subject is None or change.subject in (None, subject))
        for change in changes
    )


class EventRenderer:
    """Renders the controller's pushed env state to Telegram, given the PTB ``bot``, the
    bot-global state and the controller client — the client is what seeds the fleet this holds
    (:meth:`seed`), since a frame carries one env while the decisions taken here are made against
    all of them.

    The seven entry points are driven from the subscription's single task, one frame at a time and
    in arrival order (D142). The repaints they schedule run on tasks of their own, one per chat,
    each taking that chat's lock (``ChatLive.lock``) — the lock a handler holds across its own
    render. ``clock`` and ``sleep`` pace them, injected so a test needs no wall clock."""

    def __init__(
        self,
        application: Application,
        state: BotState,
        settings: Settings,
        controller: ControllerClient,
        sessions: SessionSets,
        timers: TimerSet,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.bot = application.bot
        # The Application itself, for the per-chat ``chat_data`` a repainted list re-stashes its
        # rows into (D146) — the same dict a handler reaches as ``context.chat_data``.
        self._application = application
        self.state = state
        self.settings = settings
        self.controller = controller
        self._sessions = sessions
        self._timers = timers
        self._clock = clock
        self._sleep = sleep
        self._fleet = FleetView()
        # The enrollment request ids whose prompt reached at least one alerts chat, for the life of
        # the process: the controller re-announces every pending request on each connect.
        self._announced: set[str] = set()

    async def seed(self) -> None:
        """Adopt the fleet as it stands, before any frame on this connection is read, and converge
        the live messages onto what was adopted.

        This is the baseline every later decision is taken against, and it is a *fetch*: the bot
        keeps no durable last-rendered store, so a restart — and every reconnect — re-reads the
        fleet rather than remembering it. The subscriber runs it on each connect, with the stream
        already open, and renders nothing until it has returned: announcing against an empty
        baseline would call the whole fleet new.

        The changes a reconnect adopts rode frames no subscriber was there to read, so each is
        marked like the frame it replaces. An env that vanished while the bot was away takes the
        departure the stream would have delivered, through :meth:`handle_gone` itself; every env
        the fetch projected is marked, while a degraded env the seed retained is not (the fetch
        carries no newer state to render it from).

        Nothing here is observed, so nothing alerts and nothing is sent: the seed's own silence
        (:meth:`~kubecoder_bot.fleet.FleetView.seed`) holds, and a repaint only ever edits. The
        process's first connect therefore renders nothing at all — no chat has a live message yet.

        The held timers are dropped here rather than fetched: the stream seeds them itself, as one
        ``timer`` frame each after this returns, and :meth:`handle_timer` adopts each of those as a
        first sighting — silently (:meth:`~kubecoder_bot.timers.TimerSet.clear`). The Timers
        screens follow the drop like a departure of every timer, and the seed frames refill them:
        the seed carries no end marker, so nothing tells a timer deleted while the stream was down
        from one whose frame has yet to arrive."""
        self._timers.clear()
        self._mark(Change(Feed.timer))
        fleet = await self.controller.list_environments()
        envs, degraded = fleet.items, set(fleet.unprojectable)
        # A degraded env — present on the share, projection faulted — is subtracted: it is absent
        # from ``items`` without having departed, and a departure taken here is terminal.
        departed = (
            {held.env_id for held in self._fleet.environments()}
            - {env.env_id for env in envs}
            - degraded
        )
        for env_id in departed:
            await self.handle_gone(env_id)
        self._fleet.seed(envs, retain=degraded)
        for env in envs:
            self._mark(Change(Feed.env, env.env_id))

    async def handle_state(self, env: Environment) -> None:
        """Render one ``state`` frame: fold the projection into the fleet the bot holds, mark it,
        and send the alerts the observation fires."""
        observed = self._fleet.observe(env)
        self._mark(Change(Feed.env, env.env_id))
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

    async def handle_gone(self, env_id: str) -> None:
        """Render one ``gone`` frame: drop the env from the fleet and its session set, and mark it.
        A repaint finding an env change for an env the fleet no longer holds is a departure, which
        backs its screens out to the env list."""
        self._fleet.forget(env_id)
        self._sessions.forget(env_id)
        self._mark(Change(Feed.env, env_id))

    async def handle_sessions(self, frame: EnvironmentSessions) -> None:
        """Render one ``sessions`` frame: adopt the env's whole session set and mark it, so an open
        Sessions list or Headless screen follows a session that appeared, ended or was retitled —
        and the ``Headless (n)`` count, which the list carries — and a session's detail or stop
        confirm backs out once its session left the set."""
        self._sessions.observe(frame.env_id, frame.sessions)
        self._mark(Change(Feed.sessions, frame.env_id))

    async def handle_notification(self, note: AgentNotification) -> None:
        """Render one ``notification`` frame — an agent's message to a human — as an alert. It
        changes no env state; its display label comes from the env the bot holds, since the frame
        carries only the fact.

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
        fleet nor any live message.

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
        """Render one ``timer`` frame: adopt the timer, mark it, and alert on a run the bot watched
        end in ``lastFailure`` — skipped or failed — and on a forced stop of an environment on the
        timer's overflow lease that ended someone's sessions. A success, a run starting, a one-off's
        failure a retry still follows and a timer first seen here alert nothing
        (:meth:`~kubecoder_bot.timers.TimerSet.observe`).

        The alerts name each environment by its visible name, read from the fleet the bot holds;
        one it does not hold is named by its env id."""
        news = self._timers.observe(timer)
        self._mark(Change(Feed.timer, timer.timer_id))
        if news.failure is not None:
            await self._alert(
                render.timer_failure_notification(
                    timer,
                    news.failure,
                    self._fleet_labels(),
                    retries_used_up=news.retries_used_up,
                )
            )
        if news.forced_stop is not None:
            await self._alert(
                render.timer_forced_stop_notification(timer, news.forced_stop, self._fleet_labels())
            )

    async def handle_timer_gone(self, timer_id: str) -> None:
        """Render one ``timer-gone`` frame: the timer is dropped from those the bot holds and
        marked. It announces nothing, and one the bot does not hold is nothing to do."""
        if self._timers.timer(timer_id) is None:
            return
        self._timers.forget(timer_id)
        self._mark(Change(Feed.timer, timer_id))

    async def aclose(self) -> None:
        """Cancel every repaint still deferred — the subscription's shutdown."""
        tasks = [chat.repaint for _, chat in self.state.chats() if chat.repaint is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- the deferred repaint ----------------------------------------------------------

    def _mark(self, change: Change) -> None:
        """Hand ``change`` to every UI chat's repaint, scheduling one where none is pending. Every
        chat is marked, whatever it shows: a handler mid-render has yet to record the view it is
        writing, and only the repaint — under the chat's lock, after that handler — can test the
        change against it."""
        for chat_id, chat in self.state.chats():
            chat.pending.add(change)
            chat.marks += 1
            if chat.repaint is None:
                chat.repaint = asyncio.create_task(self._repaint(chat_id, chat))

    async def _repaint(self, chat_id: int, chat: ChatLive) -> None:
        """Write the chat's live message until no change is pending, at most once per
        :data:`REPAINT_INTERVAL_SECONDS`. Each write renders what the bot holds when it is made, so
        the latest frame wins and the changes marked while it waited collapse into it."""
        try:
            while chat.pending or chat.shown:
                wait = chat.repainted_at + REPAINT_INTERVAL_SECONDS - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                async with chat.lock:
                    changes, chat.pending = chat.pending, set()
                    shown, chat.shown = chat.shown, set()
                    if chat.live is None:
                        continue
                    live = chat.live
                    try:
                        paint = self._paint(chat_id, live, changes, shown)
                    except Exception:  # noqa: BLE001 — a bad render must not end the chat's repaints
                        logger.exception("repainting the live message of chat %s failed", chat_id)
                        continue
                    if paint is None:
                        continue
                    rendered, view = paint
                    if await self._edit_safe(chat_id, live.message_id, rendered):
                        self.state.show(chat_id, live.message_id, view, rendered)
                    chat.repainted_at = self._clock()
        finally:
            chat.repaint = None

    def _paint(
        self, chat_id: int, live: Live, changes: set[Change], shown: set[Change]
    ) -> Paint | None:
        """What ``changes`` make of the live view: the render and the view it then shows, or
        ``None`` when the view does not depend on them. ``shown`` — what a handler's write already
        shows (``ChatLive.shown``) — only backs the view out."""
        view = live.view
        if isinstance(view, EnvListView):
            return self._env_list(view.which) if _changed(changes, Feed.env) else None
        if isinstance(view, EnvView):
            return self._paint_env(chat_id, live.message_id, view, changes, changes | shown)
        if isinstance(view, TimersView):
            return self._paint_timers(chat_id, live.message_id, view, changes, changes | shown)
        return None

    def _env_list(self, which: EnvList) -> Paint:
        return render.env_list(self._fleet.environments(), view=which), EnvListView(which)

    def _paint_env(
        self,
        chat_id: int,
        message_id: int,
        view: EnvView,
        changes: set[Change],
        departures: set[Change],
    ) -> Paint | None:
        env = self._fleet.environment(view.env_id)
        if env is None and _changed(departures, Feed.env, view.env_id):
            # Every way an env leaves the fleet is ``handle_gone``, which marks it: an env change
            # for an env the fleet does not hold is its departure.
            return self._env_list(view.origin)
        if view.screen is EnvScreen.card:
            if env is None or not _changed(changes, Feed.env, view.env_id):
                return None
            return render.env_detail(env, origin=view.origin), view
        if view.screen is EnvScreen.dialog:
            return None
        headless = view.screen is EnvScreen.headless or (
            view.screen is EnvScreen.session and render.parse_session_row_ref(view.ref)[0]
        )
        if view.screen is EnvScreen.session:
            moved = _changed(departures, Feed.sessions, view.env_id)
            if not moved or not self._session_left(view, headless=headless):
                return None
        elif not _changed(changes, Feed.sessions, view.env_id):
            return None
        chat_data = self._application.chat_data[chat_id]
        held = self._sessions.sessions(view.env_id)
        screen = EnvScreen.headless if headless else EnvScreen.sessions
        render_screen = render_headless if headless else render_sessions
        rendered = render_screen(chat_data, message_id, view.env_id, held)
        return rendered, EnvView(view.env_id, view.origin, screen)

    def _session_left(self, view: EnvView, *, headless: bool) -> bool:
        """Whether the session ``view`` shows has left its env's set. Absence counts only once a
        frame has brought the env's set, and a headless session only on a set that is the env's
        live one: with no worker status for the env the controller sends the set its next boot
        restores, which holds no headless row whether or not the session ended. Where the bot
        cannot tell the two apart, the session has not left — a repaint that backs out wrongly is
        one nothing corrects, while the next tap corrects one that stays."""
        if not self._sessions.holds(view.env_id):
            return False
        held = self._sessions.sessions(view.env_id)
        if any(session.name == view.session for session in held):
            return False
        return not headless or self._live_set(view.env_id, held)

    def _live_set(self, env_id: str, held: list[SessionView]) -> bool:
        """Whether ``held`` is certainly the env's live session set. A restore set carries no
        headless row; and the env's worker-derived fields are presence-gated on the same worker
        status the live set comes from (``setup`` is null, ``setupRunning`` false, without it)."""
        if any(session.mode is SessionMode.headless for session in held):
            return True
        env = self._fleet.environment(env_id)
        return env is not None and (env.setup is not None or env.setup_running)

    def _paint_timers(
        self,
        chat_id: int,
        message_id: int,
        view: TimersView,
        changes: set[Change],
        departures: set[Change],
    ) -> Paint | None:
        now = datetime.now(UTC)
        listing = TimersView(TimerScreen.listing)
        chat_data = self._application.chat_data[chat_id]
        if view.screen is TimerScreen.listing:
            if not _changed(changes, Feed.timer):
                return None
            return render_timer_list(chat_data, message_id, self._timers.timers(), now=now), listing
        if not _changed(departures, Feed.timer, view.timer_id):
            return None
        timer = self._timers.timer(view.timer_id)
        if timer is None:
            return render_timer_list(chat_data, message_id, self._timers.timers(), now=now), listing
        if view.screen is TimerScreen.confirm or not _changed(changes, Feed.timer, view.timer_id):
            return None
        detail = render.timer_detail(
            timer, token=view.token, index=view.index, labels=self._fleet_labels(), now=now
        )
        return detail, view

    def _fleet_labels(self) -> dict[str, str]:
        """Every held env's display label by env id — what a timer screen names an environment by.
        An env the bot does not hold is absent, and the render names it by its env id."""
        return {env.env_id: render.display_label(env) for env in self._fleet.environments()}

    async def _alert(
        self, rendered: RenderedMessage, *, degraded: RenderedMessage | None = None
    ) -> int:
        """Send an alert to every alerts chat (:func:`~kubecoder_bot.messaging.send_alert`), and
        say how many it reached."""
        return await send_alert(self.bot, self.settings.alert_chat_ids, rendered, degraded=degraded)

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> bool:
        """Edit the live message, and say whether the edit landed."""
        try:
            await send_or_edit(self.bot, chat_id, rendered, message_id)
        except Exception:  # noqa: BLE001 — message may be gone/old; the next write corrects it
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
            return False
        return True
