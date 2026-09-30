"""The timer scheduler (slice 227): a due timer runs as a prompt run (``prompt_run.py``) — a
standard headless session in the first available environment of its project.

A pass (:meth:`TimerScheduler.tick_once`) consumes every due occurrence through
:meth:`TimerService.run_pass` and starts each run as a task of its own, so a long turn never holds
the tick; it then deletes the one-offs past their retention (:meth:`TimerService.retire`). An extra
run the operator asks for (:meth:`TimerScheduler.run_now`) is the same run, started at once and
scheduled for the moment it was asked for.

What belongs to the timer wraps the run: ``running`` is filled in as the run reports how far it
got — the environment it picked or started, then its session — and the run's end is recorded in
``lastSuccess`` or ``lastFailure``, its condensed log beside it, clearing ``running``, which
publishes. A timer deleted mid-run stays deleted, and the outcome and log are discarded. A record
write that raises is retried once as ``failed / controller-error``, so only a share refusing both
leaves ``running`` set.

**The boot pass** (:meth:`TimerScheduler.recover`) handles the runs a previous controller left in
flight — the ``running`` records the store held when the scheduler was built. Each is recorded
``failed / controller-restarted`` with no log, and its session is stopped if it survived the
restart. An environment it started is claimed, and gets the guarded stop as a task of its own. A
step that raises for one lost run is logged, and that run's later steps and every other lost run
still run.
A run is never re-attached. No run starts before the boot pass is done: the loop ticks only after
it, and a run asked for earlier waits for it. A claim is one run's, not its timer's: the timer's
next run can start while the boot pass's guarded stop of its lost run still holds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial

import anyio.to_thread

from kubecoder_contracts import (
    TimerFailure,
    TimerFailureReason,
    TimerRunning,
    TimerSuccess,
)

from .prompt_run import (
    PromptRunner,
    RunEnd,
    RunFailure,
    RunReached,
    RunRequest,
    RunSuccess,
    log_end,
    logged,
)
from .timer_store import StoredTimer
from .timers import TimerService

logger = logging.getLogger(__name__)

TICK = 60.0  # seconds; cron's resolution is the minute


class TimerScheduler:
    """Runs due timers: :meth:`tick_once` is one pass, and each run it starts is a task."""

    def __init__(
        self,
        timers: TimerService,
        runner: PromptRunner,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._timers = timers
        self._runner = runner
        self._clock = clock
        self._runs: set[asyncio.Task[None]] = set()
        # The runs a previous controller left in flight: nothing in this process has run yet.
        self._lost = timers.in_flight()
        self._recovered = asyncio.Event()

    async def recover(self) -> list[asyncio.Task[None]]:
        """The boot pass over the runs a previous controller left in flight. It must finish before
        the first :meth:`tick_once`, which would otherwise read their ``running`` as a run in
        flight and consume every occurrence as overlap. Answers the guarded stops it started: the
        boot upgrade roll restarts a running environment, so one a lost run started can still be
        coming up."""
        try:
            return await self._recover()
        finally:
            self._recovered.set()

    async def _recover(self) -> list[asyncio.Task[None]]:
        lost, self._lost = self._lost, []
        stops: list[asyncio.Task[None]] = []
        for timer in lost:
            run = timer.running
            assert run is not None  # in_flight answers only the timers whose run is set
            logger.warning(
                "timer %s: the run scheduled for %s was lost to a controller restart",
                timer.timer_id,
                run.scheduled_for.isoformat(),
            )
            end = RunFailure(
                ended_at=self._clock(),
                reason=TimerFailureReason.controller_restarted,
                env_id=run.env_id,
                session_name=run.session_name,
            )
            await logged(
                anyio.to_thread.run_sync(
                    self._timers.finish, timer.timer_id, _record(run, end), None
                ),
                "timer %s: the lost run's outcome could not be recorded",
                timer.timer_id,
            )
            if run.env_id is None:
                continue
            label = _label(timer.timer_id)
            if run.session_name is not None:
                await logged(
                    self._runner.end_lost_session(label, run.env_id, run.session_name),
                    "timer %s: ending the lost run's session raised",
                    timer.timer_id,
                )
            if run.started_environment:
                stop = self._runner.lost_run_stop(label, run.env_id, run.session_name)
                stops.append(self._spawn(stop, f"timer-stop-{timer.timer_id}"))
        return stops

    async def tick_once(self) -> list[asyncio.Task[None]]:
        """Consume every due occurrence, start a run for each timer that had none in flight, and
        delete the one-offs past their retention. Answers the runs started."""
        now = self._clock()
        started = await anyio.to_thread.run_sync(self._timers.run_pass, now)
        runs = [self._spawn(self._run(timer), f"timer-run-{timer.timer_id}") for timer in started]
        await anyio.to_thread.run_sync(self._timers.retire, now)
        return runs

    async def run_now(self, timer_id: str) -> StoredTimer:
        """Start an extra run of the timer, as :meth:`TimerService.run_now` marks it, and answer the
        timer with ``running`` set. The run itself waits for the boot pass."""
        timer = await anyio.to_thread.run_sync(self._timers.run_now, timer_id)
        logger.info("timer %s: a run now was asked for", timer_id)
        self._spawn(self._run_once_recovered(timer), f"timer-run-{timer_id}")
        return timer

    async def _run_once_recovered(self, timer: StoredTimer) -> None:
        await self._recovered.wait()
        await self._run(timer)

    def _spawn(self, work: Coroutine[None, None, None], name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(work, name=name)
        self._runs.add(task)
        task.add_done_callback(self._runs.discard)
        return task

    async def stop(self) -> None:
        """Cancel every run in flight. A cancelled run records nothing and ends no session."""
        runs = list(self._runs)
        for task in runs:
            task.cancel()
        for task in runs:
            with suppress(asyncio.CancelledError):
                await task

    async def _run(self, timer: StoredTimer) -> None:
        run = timer.running
        assert run is not None  # run_pass answers only the timers whose run it started
        timer_id = timer.timer_id
        logger.info(
            "timer %s: run scheduled for %s started", timer_id, run.scheduled_for.isoformat()
        )
        reached: RunReached | None = None

        async def report(now: RunReached) -> None:
            nonlocal reached
            reached = now
            await anyio.to_thread.run_sync(
                partial(
                    self._timers.update_running,
                    timer_id,
                    env_id=now.env_id,
                    started_environment=now.started_environment,
                    session_name=now.session_name,
                )
            )

        request = RunRequest(
            repo=timer.repo,
            prompt=timer.prompt,
            model=timer.model,
            reasoning_effort=timer.reasoning_effort,
        )
        label = _label(timer_id)
        end = await self._runner.run(request, label, report)
        try:
            record = _record(run, end)
            await anyio.to_thread.run_sync(self._timers.finish, timer_id, record, end.log)
        except Exception:  # noqa: BLE001 — one run's fault must not reach the loop
            logger.exception("timer %s: the run's outcome could not be recorded", timer_id)
            retry = RunFailure(
                ended_at=self._clock(),
                reason=TimerFailureReason.controller_error,
                env_id=reached.env_id if reached is not None else None,
                session_name=reached.session_name if reached is not None else None,
                conversation_id=end.conversation_id,
                log=end.log,
            )
            log_end(label, retry)
            await logged(
                anyio.to_thread.run_sync(
                    self._timers.finish, timer_id, _record(run, retry), retry.log
                ),
                "timer %s: the run's outcome could not be recorded",
                timer_id,
            )


class TimerLoop:
    """The periodic driver for :meth:`TimerScheduler.tick_once`: an ``asyncio`` task, because a
    run drives the shared async worker client. The boot pass (:meth:`TimerScheduler.recover`) and
    the first tick wait for the boot upgrade roll, which restarts running environments; a run
    started under it would lose its pod mid-turn."""

    def __init__(self, scheduler: TimerScheduler, *, tick: float = TICK) -> None:
        self._scheduler = scheduler
        self._tick = tick
        self._task: asyncio.Task[None] | None = None

    def start(self, after: asyncio.Future[None]) -> None:
        """Start ticking once ``after`` — the boot upgrade roll — is done."""
        if self._task is not None:
            return
        logger.info("timer loop starting (tick=%.0fs)", self._tick)
        self._task = asyncio.create_task(self._loop(after), name="timers")

    async def stop(self) -> None:
        """Stop ticking, then cancel every run in flight."""
        if self._task is None:
            return
        logger.info("timer loop stopping")
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        await self._scheduler.stop()

    async def _loop(self, after: asyncio.Future[None]) -> None:
        # asyncio.wait rather than awaiting `after`: cancelling this task must not cancel the roll.
        await asyncio.wait([after])
        try:
            await self._scheduler.recover()
        except Exception:  # noqa: BLE001 — a boot-pass failure must never kill the loop
            logger.exception("timer boot pass raised")
        while True:
            await self.tick_once()
            await asyncio.sleep(self._tick)

    async def tick_once(self) -> None:
        try:
            await self._scheduler.tick_once()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("timer pass raised")


def _label(timer_id: str) -> str:
    """How a timer's run is named in log lines and in another run's judged detail."""
    return f"timer {timer_id}"


def _record(run: TimerRunning, end: RunEnd) -> TimerSuccess | TimerFailure:
    """The timer record of the run ``running`` held, ended as ``end``."""
    if isinstance(end, RunSuccess):
        return TimerSuccess(
            scheduled_for=run.scheduled_for,
            started_at=run.started_at,
            ended_at=end.ended_at,
            env_id=end.env_id,
            session_name=end.session_name,
            result=end.result,
            conversation_id=end.conversation_id,
        )
    return TimerFailure(
        scheduled_for=run.scheduled_for,
        started_at=run.started_at,
        ended_at=end.ended_at,
        outcome=end.outcome,
        reason=end.reason,
        env_id=end.env_id,
        session_name=end.session_name,
        result=end.result,
        judged=end.judged,
        conversation_id=end.conversation_id,
    )
