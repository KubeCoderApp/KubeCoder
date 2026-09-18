"""The timer scheduler (slice 227): a due timer runs as a standard headless session in the first
available environment of its project.

A pass (:meth:`TimerScheduler.tick_once`) consumes every due occurrence through
:meth:`TimerService.run_pass` and starts each run as a task of its own, so a long turn never holds
the tick. A run then:

1. **picks** an environment. Candidates are the project's environments, matched by slug, in the
   shared visible-name order; the pick is the first one available. An environment is available
   when it is ``running`` in normal mode, has no lifecycle job in flight and no setup running, is
   claimed by no other run, and a live read of its worker's sessions finds none working. A project
   with no environment gives ``skipped / no-environment``; one with none available gives
   ``skipped / in-use``, naming every environment it judged and why.
2. **drives** a headless session there: create it with the timer's ``model`` /
   ``reasoningEffort``, send the prompt, and read the response stream to its terminal result,
   reopening the stream when it ends short of one. ``timers.runTimeoutMinutes`` bounds the turn
   from the send; on expiry the turn is interrupted. The session is ended in every outcome that
   created one.
3. **records** ``lastSuccess`` or ``lastFailure`` and clears ``running``, which publishes. A timer
   deleted mid-run stays deleted, and the outcome is discarded.

**A run's claim.** From its pick until the run is done with the environment, the run holds a claim
on it that every other pick honours, whatever the worker reports: a freshly created headless
session reads idle until its prompt is sent, so a live read alone would let two runs take one
environment. Picks are serialised, so the runs one pass starts pick in the order it started them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing, suppress
from datetime import UTC, datetime, timedelta
from functools import partial

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    Environment,
    EnvMode,
    EnvStatus,
    HeadlessCreateRequest,
    LogEvent,
    ProblemType,
    ResultEvent,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerJudgedEnvironment,
    TimerRunning,
    TimerSuccess,
    visible_name_key,
)

from .env_gate import JobKind
from .environment_service import EnvironmentService
from .errors import ProblemException
from .sessions import SessionService
from .store import EnvironmentStore
from .timer_store import StoredTimer
from .timers import TimerService, project_slug

logger = logging.getLogger(__name__)

TICK = 60.0  # seconds; cron's resolution is the minute

# The most of a run's result text a record keeps, in UTF-8 bytes. A longer text keeps its tail,
# behind the mark.
RESULT_LIMIT_BYTES = 4096
CLAMP_MARK = "…"

# Seconds between a response stream ending short of the turn's result and its reopening.
REOPEN_DELAY = 1.0

_SKIP_REASONS = (
    TimerFailureReason.in_use,
    TimerFailureReason.no_environment,
    TimerFailureReason.no_capacity,
)

_JOB_IN_FLIGHT = {
    JobKind.bringup: "a bring-up is in flight",
    JobKind.teardown: "a teardown is in flight",
}


def clamp_result(text: str) -> str:
    """``text`` within :data:`RESULT_LIMIT_BYTES`, keeping its tail when it is longer."""
    raw = text.encode()
    if len(raw) <= RESULT_LIMIT_BYTES:
        return text
    keep = RESULT_LIMIT_BYTES - len(CLAMP_MARK.encode())
    return CLAMP_MARK + raw[-keep:].decode("utf-8", "ignore")


class TimerScheduler:
    """Runs due timers: :meth:`tick_once` is one pass, and each run it starts is a task."""

    def __init__(
        self,
        timers: TimerService,
        env_store: EnvironmentStore,
        env_service: EnvironmentService,
        sessions: SessionService,
        *,
        run_timeout: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reopen_delay: float = REOPEN_DELAY,
    ) -> None:
        self._timers = timers
        self._envs = env_store
        self._env_service = env_service
        self._sessions = sessions
        self._run_timeout = run_timeout
        self._clock = clock
        self._reopen_delay = reopen_delay
        # env id → the id of the timer whose run holds it. Touched on the event loop only.
        self._claims: dict[str, str] = {}
        self._pick_lock = asyncio.Lock()
        self._runs: set[asyncio.Task[None]] = set()

    async def tick_once(self) -> list[asyncio.Task[None]]:
        """Consume every due occurrence, and start a run for each timer that had none in flight.
        Answers the runs started."""
        started = await anyio.to_thread.run_sync(self._timers.run_pass, self._clock())
        tasks: list[asyncio.Task[None]] = []
        for timer in started:
            task = asyncio.create_task(self._run(timer), name=f"timer-run-{timer.timer_id}")
            self._runs.add(task)
            task.add_done_callback(self._runs.discard)
            tasks.append(task)
        return tasks

    async def stop(self) -> None:
        """Cancel every run in flight. A cancelled run records nothing and ends no session."""
        runs = list(self._runs)
        for task in runs:
            task.cancel()
        for task in runs:
            with suppress(asyncio.CancelledError):
                await task

    # --- one run -------------------------------------------------------------------------

    async def _run(self, timer: StoredTimer) -> None:
        run = timer.running
        assert run is not None  # run_pass answers only the timers whose run it started
        logger.info(
            "timer %s: run for the occurrence of %s started",
            timer.timer_id,
            run.scheduled_for.isoformat(),
        )
        try:
            record = await self._execute(timer, run)
            _log_outcome(timer.timer_id, record)
            await anyio.to_thread.run_sync(self._timers.finish, timer.timer_id, record)
        except Exception:  # noqa: BLE001 — one run's fault must not reach the loop
            logger.exception("timer %s: the run raised and recorded no outcome", timer.timer_id)
        finally:
            self._release(timer.timer_id)

    async def _execute(self, timer: StoredTimer, run: TimerRunning) -> TimerSuccess | TimerFailure:
        async with self._pick_lock:
            candidates = await anyio.to_thread.run_sync(self._candidates, timer.repo)
            if not candidates:
                return self._failure(run, TimerFailureReason.no_environment)
            env_id, judged = await self._pick(timer.timer_id, candidates)
        if env_id is None:
            return self._failure(run, TimerFailureReason.in_use, judged=judged)
        await anyio.to_thread.run_sync(
            partial(self._timers.update_running, timer.timer_id, env_id=env_id)
        )
        return await self._drive(timer, run, env_id)

    def _candidates(self, repo: str) -> list[Environment]:
        """The project's environments in visible-name order: the display name, else the env id."""
        slug = project_slug(repo)
        envs = [env for env in self._envs.list().items if project_slug(env.repo) == slug]
        return sorted(envs, key=lambda env: visible_name_key(env.name or env.env_id))

    async def _pick(
        self, timer_id: str, candidates: Sequence[Environment]
    ) -> tuple[str | None, list[TimerJudgedEnvironment]]:
        """Claim the first available candidate for ``timer_id``'s run: its env id, else ``None``,
        with every candidate judged before it and why."""
        judged: list[TimerJudgedEnvironment] = []
        for env in candidates:
            detail = self._unavailable(env) or await self._working(env.env_id)
            if detail is None:
                self._claims[env.env_id] = timer_id
                return env.env_id, judged
            judged.append(TimerJudgedEnvironment(env_id=env.env_id, detail=detail))
        return None, judged

    def _unavailable(self, env: Environment) -> str | None:
        """Why ``env`` cannot take a run, as far as the controller's own state tells; else
        ``None``."""
        holder = self._claims.get(env.env_id)
        if holder is not None:
            return f"taken by the run of timer {holder}"
        # `running` is derived only for an env with no recorded error (status.derive_status).
        if env.status is not EnvStatus.running:
            return f"not running ({env.status})"
        if env.mode is not EnvMode.normal:
            return f"in {env.mode} mode"
        job = self._env_service.job_in_flight(env.env_id)
        if job is not None:
            return _JOB_IN_FLIGHT[job]
        if env.setup_running:
            return "its setup is still running"
        return None

    async def _working(self, env_id: str) -> str | None:
        """The live read: why ``env_id``'s sessions keep it from taking a run, else ``None``."""
        try:
            listing = await self._sessions.list(env_id)
        except ProblemException as exc:
            return exc.problem.title
        working = [session.name for session in listing.sessions if session.working]
        if not working:
            return None
        if len(working) == 1:
            return f"session {working[0]} is working"
        return f"sessions {', '.join(working)} are working"

    async def _drive(
        self, timer: StoredTimer, run: TimerRunning, env_id: str
    ) -> TimerSuccess | TimerFailure:
        request = HeadlessCreateRequest(model=timer.model, reasoning_effort=timer.reasoning_effort)
        try:
            session = await self._sessions.create_headless(env_id, request)
        except ProblemException as exc:
            return self._failure(run, _problem_reason(timer.timer_id, exc), env_id=env_id)
        name = session.name
        await anyio.to_thread.run_sync(
            partial(self._timers.update_running, timer.timer_id, session_name=name)
        )
        result: ResultEvent | None = None
        reason: TimerFailureReason | None = None
        try:
            result = await self._turn(env_id, name, timer.prompt)
        except TimeoutError:
            await self._interrupt(env_id, name)
            reason = TimerFailureReason.timeout
        except ProblemException as exc:
            reason = _problem_reason(timer.timer_id, exc)
        await self._end(env_id, name)
        if result is None:
            assert reason is not None
            return self._failure(run, reason, env_id=env_id, session_name=name)
        text = clamp_result(result.result or "")
        if result.is_error or result.interrupted:
            return self._failure(
                run,
                TimerFailureReason.turn_error,
                env_id=env_id,
                session_name=name,
                result=text or None,
            )
        return TimerSuccess(
            scheduled_for=run.scheduled_for,
            started_at=run.started_at,
            ended_at=self._clock(),
            env_id=env_id,
            session_name=name,
            result=text,
        )

    async def _turn(self, env_id: str, name: str, prompt: str) -> ResultEvent:
        """Send ``prompt`` and read the response stream to the turn's result, within the run
        timeout."""
        async with asyncio.timeout(self._run_timeout.total_seconds()):
            await self._sessions.send(env_id, name, prompt)
            offset: int | None = None
            while True:
                stream = await self._sessions.response(env_id, name, None, offset)
                result, offset = await _read_result(stream, offset)
                if result is not None:
                    return result
                logger.info(
                    "timer run: the response stream of %s/%s ended short of the turn's result; "
                    "reopening it",
                    env_id,
                    name,
                )
                await asyncio.sleep(self._reopen_delay)

    async def _interrupt(self, env_id: str, name: str) -> None:
        try:
            await self._sessions.interrupt(env_id, name)
        except ProblemException as exc:
            logger.warning(
                "timer run: the timed-out turn of %s/%s could not be interrupted: %s",
                env_id,
                name,
                exc.problem.title,
            )

    async def _end(self, env_id: str, name: str) -> None:
        try:
            await self._sessions.stop(env_id, name)
        except ProblemException as exc:
            logger.warning(
                "timer run: session %s/%s could not be ended: %s",
                env_id,
                name,
                exc.problem.title,
            )

    def _failure(
        self,
        run: TimerRunning,
        reason: TimerFailureReason,
        *,
        env_id: str | None = None,
        session_name: str | None = None,
        result: str | None = None,
        judged: list[TimerJudgedEnvironment] | None = None,
    ) -> TimerFailure:
        outcome = (
            TimerFailureOutcome.skipped if reason in _SKIP_REASONS else TimerFailureOutcome.failed
        )
        return TimerFailure(
            scheduled_for=run.scheduled_for,
            started_at=run.started_at,
            ended_at=self._clock(),
            outcome=outcome,
            reason=reason,
            env_id=env_id,
            session_name=session_name,
            result=result,
            judged=judged or [],
        )

    def _release(self, timer_id: str) -> None:
        for env_id in [env for env, holder in self._claims.items() if holder == timer_id]:
            del self._claims[env_id]


class TimerLoop:
    """The periodic driver for :meth:`TimerScheduler.tick_once`: an ``asyncio`` task, because a
    run drives the shared async worker client. The first pass waits for the boot upgrade roll,
    which restarts running environments; a run started under it would lose its pod mid-turn."""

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
        while True:
            await self.tick_once()
            await asyncio.sleep(self._tick)

    async def tick_once(self) -> None:
        try:
            await self._scheduler.tick_once()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("timer pass raised")


async def _read_result(
    stream: AsyncGenerator[bytes], offset: int | None
) -> tuple[ResultEvent | None, int | None]:
    """Read a headless response stream (the worker's SSE, passed through) to the turn's result.
    Answers the result, else ``None`` when the stream ended short of one, and the log offset read
    up to, which reopens the stream past the lines already read."""
    event: str | None = None
    data = ""
    pending = b""
    async with aclosing(stream):
        try:
            async for chunk in stream:
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8").removesuffix("\r")
                    if line.startswith("event:"):
                        event = line.removeprefix("event:").strip()
                    elif line.startswith("data:"):
                        data = line.removeprefix("data:").removeprefix(" ")
                    elif not line:
                        if event == "result":
                            return ResultEvent.model_validate_json(data), offset
                        if event == "log":
                            offset = LogEvent.model_validate_json(data).offset
                        event, data = None, ""
        except httpx.TransportError as exc:
            logger.info("timer run: the response stream dropped: %r", exc)
    return None, offset


def _problem_reason(timer_id: str, exc: ProblemException) -> TimerFailureReason:
    """The reason a refused session call gives a run: ``worker-unreachable`` when the worker did
    not answer or its environment stopped under the run, ``turn-error`` for any other refusal."""
    logger.warning("timer %s: a session call of its run was refused: %s", timer_id, exc.problem)
    if exc.problem.type in (ProblemType.worker_unreachable, ProblemType.conflict):
        return TimerFailureReason.worker_unreachable
    return TimerFailureReason.turn_error


def _log_outcome(timer_id: str, record: TimerSuccess | TimerFailure) -> None:
    if isinstance(record, TimerSuccess):
        logger.info(
            "timer %s: run succeeded in %s (%s)", timer_id, record.env_id, record.session_name
        )
        return
    judged = "; ".join(f"{j.env_id}: {j.detail}" for j in record.judged)
    log = logger.info if record.outcome is TimerFailureOutcome.skipped else logger.warning
    log(
        "timer %s: run %s / %s%s",
        timer_id,
        record.outcome,
        record.reason,
        f" — judged {judged}" if judged else "",
    )
