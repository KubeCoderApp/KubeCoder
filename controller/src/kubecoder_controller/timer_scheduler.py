"""The timer scheduler (slice 227): a due timer runs as a standard headless session in the first
available environment of its project.

A pass (:meth:`TimerScheduler.tick_once`) consumes every due occurrence through
:meth:`TimerService.run_pass` and starts each run as a task of its own, so a long turn never holds
the tick; it then deletes the one-offs past their retention (:meth:`TimerService.retire`). An extra
run the operator asks for (:meth:`TimerScheduler.run_now`) is the same run, started at once and
scheduled for the moment it was asked for. A run then:

1. **picks** an environment. Candidates are the project's environments, matched by slug, in the
   shared visible-name order; the pick is the first one available. An environment is available
   when it is ``running`` in normal mode, has no lifecycle job in flight and no setup running, is
   claimed by no other run, and a live read of its worker's sessions finds none working. A project
   with no environment gives ``skipped / no-environment``.
2. **starts** one when none is available: the first ``stopped`` candidate, in the same order, in
   normal mode with no recorded error and claimed by no other run. The run holds for it to settle,
   then reads it live again. With no such candidate the run is ``skipped / in-use``, naming every
   environment it judged and why; the start refused admission is ``skipped / no-capacity``; a start
   that does not settle is ``failed / start``; an environment taken meanwhile is
   ``skipped / in-use``.
3. **drives** a headless session there: create it with the timer's ``model`` /
   ``reasoningEffort``, send the prompt, and read the response stream to its terminal result,
   reopening the stream when it ends short of one. ``timers.runTimeoutMinutes`` bounds the turn
   from the send; on expiry the turn is interrupted. The session is ended in every outcome that
   created one.
4. **stops** an environment the run started, in every outcome after the start (the guarded stop).
   It holds, on the wait's default budget, until no lifecycle job on the environment is pending and
   it has come up or come to rest, then stops it unless it is ``stopped``, ``error`` or
   ``deleting``, another run claims it, or a live read finds a session other than the run's own
   working. One still coming up when the hold runs out is stopped.
5. **records** ``lastSuccess`` or ``lastFailure`` and clears ``running``, which publishes. A timer
   deleted mid-run stays deleted, and the outcome is discarded.

**A run that raises** outside the endings above is settled from how far it got: its session is
ended if it created one, an environment it started gets the guarded stop, and it is recorded
``failed / controller-error`` with the environment and session it reached. Each of those steps
that raises is logged and the next still runs, so only a share refusing the record's write leaves
``running`` set.

**A run's claim.** From its pick until the run is done with the environment, the run holds a claim
on it that every other pick honours, whatever the worker reports: a freshly created headless
session reads idle until its prompt is sent, so a live read alone would let two runs take one
environment. Picks are serialised, so the runs one pass starts pick in the order it started them.
An environment a run is starting is claimed too: a start re-submits a bring-up for any environment
not yet ``running``, so the claim is what keeps a second run from starting it again. A claim is
one run's, not its timer's: the timer's next run can start while the boot pass's guarded stop of
its lost run still holds.

**The boot pass** (:meth:`TimerScheduler.recover`) handles the runs a previous controller left in
flight — the ``running`` records the store held when the scheduler was built. Each is recorded
``failed / controller-restarted`` and its session is stopped if it survived the restart. An
environment it started is claimed, and gets the guarded stop as a task of its own. A step that
raises for one lost run is logged, and that run's later steps and every other lost run still run.
A run is never re-attached. No run starts before the boot pass is done: the loop ticks only after
it, and a run asked for earlier waits for it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from contextlib import aclosing, suppress
from datetime import UTC, datetime, timedelta
from functools import partial

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    Environment,
    EnvMode,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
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
from .env_wait import DEFAULT_WAIT_MS, EnvWaitService
from .environment_service import EnvironmentService
from .errors import ProblemException
from .metadata import MetadataStore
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

# The statuses the guarded stop leaves an environment in: nothing to stop, or, for `error`, the
# evidence the operator reads.
_LEFT_AS_IT_IS = frozenset({EnvStatus.stopped, EnvStatus.error, EnvStatus.deleting})

_JOB_IN_FLIGHT = {
    JobKind.bringup: "a bring-up is in flight",
    JobKind.teardown: "a teardown is in flight",
}


class _Claim:
    """One run's hold on the environment it picked or started. Compared by identity."""

    def __init__(self, timer_id: str) -> None:
        self.timer_id = timer_id


class _Progress:
    """How far a run got — the environment and session it reached, and the cleanup it still owes
    them: what a run that raised is settled from."""

    def __init__(self) -> None:
        self.env_id: str | None = None
        self.session_name: str | None = None
        self.session_open = False  # the session exists and has not been ended
        self.stop_owed = False  # the run started env_id and its guarded stop has not returned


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
        metadata_store: MetadataStore,
        env_service: EnvironmentService,
        env_waiter: EnvWaitService,
        sessions: SessionService,
        *,
        run_timeout: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reopen_delay: float = REOPEN_DELAY,
    ) -> None:
        self._timers = timers
        self._envs = env_store
        self._meta = metadata_store
        self._env_service = env_service
        self._waiter = env_waiter
        self._sessions = sessions
        self._run_timeout = run_timeout
        self._clock = clock
        self._reopen_delay = reopen_delay
        # env id → the claim of the run that holds it. Touched on the event loop only.
        self._claims: dict[str, _Claim] = {}
        self._pick_lock = asyncio.Lock()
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
            record = self._failure(
                run,
                TimerFailureReason.controller_restarted,
                env_id=run.env_id,
                session_name=run.session_name,
            )
            await _logged(
                anyio.to_thread.run_sync(self._timers.finish, timer.timer_id, record),
                "timer %s: the lost run's outcome could not be recorded",
                timer.timer_id,
            )
            if run.env_id is None:
                continue
            if run.session_name is not None:
                await _logged(
                    self._end_lost(timer.timer_id, run.env_id, run.session_name),
                    "timer %s: ending the lost run's session raised",
                    timer.timer_id,
                )
            if run.started_environment:
                claim = _Claim(timer.timer_id)
                self._claims[run.env_id] = claim
                stop = self._stop_lost(claim, run.env_id, run.session_name)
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

    # --- one run -------------------------------------------------------------------------

    async def _run(self, timer: StoredTimer) -> None:
        run = timer.running
        assert run is not None  # run_pass answers only the timers whose run it started
        logger.info(
            "timer %s: run scheduled for %s started",
            timer.timer_id,
            run.scheduled_for.isoformat(),
        )
        claim = _Claim(timer.timer_id)
        progress = _Progress()
        try:
            record = await self._execute(timer, run, claim, progress)
            _log_outcome(timer.timer_id, record)
            await anyio.to_thread.run_sync(self._timers.finish, timer.timer_id, record)
        except Exception:  # noqa: BLE001 — one run's fault must not reach the loop
            logger.exception("timer %s: the run raised an error it does not handle", timer.timer_id)
            await self._settle_raised(timer.timer_id, run, claim, progress)
        finally:
            self._release(claim)

    async def _settle_raised(
        self, timer_id: str, run: TimerRunning, claim: _Claim, progress: _Progress
    ) -> None:
        """End a run that raised outside the endings it maps: end its session, give an environment
        it started the guarded stop, and record it ``failed / controller-error``."""
        env_id, name = progress.env_id, progress.session_name
        if progress.session_open:
            assert env_id is not None and name is not None
            await _logged(
                self._end(env_id, name), "timer %s: ending the run's session raised", timer_id
            )
        if progress.stop_owed:
            assert env_id is not None
            await _logged(
                self._guarded_stop(claim, env_id, name),
                "timer %s: the run's guarded stop raised",
                timer_id,
            )
        record = self._failure(
            run, TimerFailureReason.controller_error, env_id=env_id, session_name=name
        )
        _log_outcome(timer_id, record)
        await _logged(
            anyio.to_thread.run_sync(self._timers.finish, timer_id, record),
            "timer %s: the run's outcome could not be recorded",
            timer_id,
        )

    async def _stop_lost(self, claim: _Claim, env_id: str, own_session: str | None) -> None:
        try:
            await self._guarded_stop(claim, env_id, own_session)
        except Exception:  # noqa: BLE001 — one run's fault must not reach the loop
            logger.exception("timer %s: the lost run's guarded stop raised", claim.timer_id)
        finally:
            self._release(claim)

    async def _execute(
        self, timer: StoredTimer, run: TimerRunning, claim: _Claim, progress: _Progress
    ) -> TimerSuccess | TimerFailure:
        async with self._pick_lock:
            candidates = await anyio.to_thread.run_sync(self._candidates, timer.repo)
            if not candidates:
                return self._failure(run, TimerFailureReason.no_environment)
            env_id, judged = await self._pick(claim, candidates)
            to_start = None if env_id is not None else await self._pick_stopped(claim, candidates)
        if env_id is not None:
            progress.env_id = env_id
            await anyio.to_thread.run_sync(
                partial(self._timers.update_running, timer.timer_id, env_id=env_id)
            )
            return await self._drive(timer, run, env_id, progress)
        if to_start is None:
            return self._failure(run, TimerFailureReason.in_use, judged=judged)
        return await self._start(timer, run, claim, to_start, judged, progress)

    def _candidates(self, repo: str) -> list[Environment]:
        """The project's environments in visible-name order: the display name, else the env id."""
        slug = project_slug(repo)
        envs = [env for env in self._envs.list().items if project_slug(env.repo) == slug]
        return sorted(envs, key=lambda env: visible_name_key(env.name or env.env_id))

    async def _pick(
        self, claim: _Claim, candidates: Sequence[Environment]
    ) -> tuple[str | None, list[TimerJudgedEnvironment]]:
        """Claim the first available candidate for ``claim``'s run: its env id, else ``None``,
        with every candidate judged before it and why."""
        judged: list[TimerJudgedEnvironment] = []
        for env in candidates:
            detail = self._unavailable(env, claim) or await self._working(env.env_id)
            if detail is None:
                self._claims[env.env_id] = claim
                return env.env_id, judged
            judged.append(TimerJudgedEnvironment(env_id=env.env_id, detail=detail))
        return None, judged

    async def _pick_stopped(self, claim: _Claim, candidates: Sequence[Environment]) -> str | None:
        """Claim the first candidate ``claim``'s run may start: ``stopped``, in normal mode, with no
        recorded error, and claimed by no other run. Its env id, else ``None``."""
        for env in candidates:
            if (
                env.env_id in self._claims
                or env.status is not EnvStatus.stopped
                or env.mode is not EnvMode.normal
            ):
                continue
            meta = await anyio.to_thread.run_sync(self._meta.read, env.env_id)
            if meta is None or meta.has_error:
                continue
            self._claims[env.env_id] = claim
            return env.env_id
        return None

    def _unavailable(self, env: Environment, claim: _Claim) -> str | None:
        """Why ``env`` cannot take ``claim``'s run, as far as the controller's own state tells;
        else ``None``."""
        claimed = self._claimed_by_another(env.env_id, claim)
        if claimed is not None:
            return claimed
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

    def _claimed_by_another(self, env_id: str, claim: _Claim) -> str | None:
        holder = self._claims.get(env_id)
        if holder is None or holder is claim:
            return None
        return f"taken by the run of timer {holder.timer_id}"

    async def _working(self, env_id: str, besides: str | None = None) -> str | None:
        """The live read: why ``env_id``'s sessions — all but ``besides`` — keep it from taking a
        run, else ``None``."""
        try:
            listing = await self._sessions.list(env_id)
        except ProblemException as exc:
            return exc.problem.title
        working = [
            session.name
            for session in listing.sessions
            if session.working and session.name != besides
        ]
        if not working:
            return None
        if len(working) == 1:
            return f"session {working[0]} is working"
        return f"sessions {', '.join(working)} are working"

    async def _start(
        self,
        timer: StoredTimer,
        run: TimerRunning,
        claim: _Claim,
        env_id: str,
        judged: list[TimerJudgedEnvironment],
        progress: _Progress,
    ) -> TimerSuccess | TimerFailure:
        """Start ``env_id`` for the run and, once it has settled, drive the run there. Whatever
        follows the start, the run ends in :meth:`_guarded_stop`."""
        try:
            starting = await anyio.to_thread.run_sync(self._env_service.start, env_id)
        except ProblemException as exc:
            if exc.problem.type == ProblemType.admission_blocked:
                return self._failure(run, TimerFailureReason.no_capacity, judged=judged)
            return self._start_failed(run, env_id, exc.problem.title)
        logger.info("timer %s: starting %s for its run", timer.timer_id, env_id)
        progress.env_id = env_id
        progress.stop_owed = True
        await anyio.to_thread.run_sync(
            partial(
                self._timers.update_running,
                timer.timer_id,
                env_id=env_id,
                started_environment=True,
            )
        )
        record = await self._on_started(timer, run, claim, starting, judged, progress)
        await self._guarded_stop(claim, env_id, record.session_name)
        progress.stop_owed = False
        return record

    async def _on_started(
        self,
        timer: StoredTimer,
        run: TimerRunning,
        claim: _Claim,
        starting: Environment,
        judged: list[TimerJudgedEnvironment],
        progress: _Progress,
    ) -> TimerSuccess | TimerFailure:
        env_id = starting.env_id
        held = await self._waiter.hold(
            env_id, starting, EnvWait.settled, DEFAULT_WAIT_MS, anchored=True
        )
        if held.outcome is not EnvWaitOutcome.answered:
            minutes = DEFAULT_WAIT_MS // 60_000
            return self._start_failed(
                run, env_id, f"not settled {minutes} minutes after its start ({held.env.status})"
            )
        if held.env.status is not EnvStatus.running:
            return self._start_failed(run, env_id, f"{held.env.status} after its start")
        detail = self._unavailable(held.env, claim) or await self._working(env_id)
        if detail is not None:
            # The started environment keeps its place among the judged, with its new verdict.
            after = TimerJudgedEnvironment(env_id=env_id, detail=f"after its start: {detail}")
            rejudged = [after if j.env_id == env_id else j for j in judged]
            return self._failure(run, TimerFailureReason.in_use, env_id=env_id, judged=rejudged)
        return await self._drive(timer, run, env_id, progress)

    def _start_failed(self, run: TimerRunning, env_id: str, detail: str) -> TimerFailure:
        return self._failure(
            run,
            TimerFailureReason.start,
            env_id=env_id,
            judged=[TimerJudgedEnvironment(env_id=env_id, detail=detail)],
        )

    async def _guarded_stop(self, claim: _Claim, env_id: str, own_session: str | None) -> None:
        """Stop ``env_id``, which ``claim``'s run started, after :meth:`_at_rest`'s hold, unless it
        is ``stopped``, ``error`` or ``deleting``, or something else is using it: another run's
        claim, or — on a live read of a ``running`` one — a working session other than
        ``own_session``. An environment the read cannot reach is left as it is; one still coming up
        is stopped."""
        timer_id = claim.timer_id
        env = await self._at_rest(env_id)
        if env is None:
            return
        detail = (
            (f"it is {env.status}" if env.status in _LEFT_AS_IT_IS else None)
            or self._claimed_by_another(env_id, claim)
            or (
                await self._working(env_id, besides=own_session)
                if env.status is EnvStatus.running
                else None
            )
        )
        if detail is not None:
            logger.info(
                "timer %s: %s, which its run started, is not stopped: %s", timer_id, env_id, detail
            )
            return
        try:
            await anyio.to_thread.run_sync(self._env_service.stop, env_id)
        except ProblemException as exc:
            logger.warning(
                "timer %s: %s, which its run started, could not be stopped: %s",
                timer_id,
                env_id,
                exc.problem.title,
            )
            return
        logger.info("timer %s: stopped %s, which its run started", timer_id, env_id)

    async def _at_rest(self, env_id: str) -> Environment | None:
        """``env_id`` once no lifecycle job on it is pending and it reads ``running``,
        ``stopped``, ``error`` or ``deleting``, or as it stands when the wait's default budget runs
        out first; ``None`` when it is gone. The run's record waits on this hold, and an
        environment can read ``starting`` indefinitely (a stuck image pull)."""
        env = await anyio.to_thread.run_sync(self._envs.get, env_id)
        if env is None:
            return None
        held = await self._waiter.hold(env_id, env, EnvWait.ready, DEFAULT_WAIT_MS, anchored=True)
        if held.outcome is not EnvWaitOutcome.answered:
            logger.info("%s is not at rest after the hold (%s)", env_id, held.env.status)
        return held.env

    async def _drive(
        self, timer: StoredTimer, run: TimerRunning, env_id: str, progress: _Progress
    ) -> TimerSuccess | TimerFailure:
        request = HeadlessCreateRequest(model=timer.model, reasoning_effort=timer.reasoning_effort)
        try:
            session = await self._sessions.create_headless(env_id, request)
        except ProblemException as exc:
            return self._failure(run, _problem_reason(timer.timer_id, exc), env_id=env_id)
        name = session.name
        progress.session_name = name
        progress.session_open = True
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
        progress.session_open = False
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

    async def _end_lost(self, timer_id: str, env_id: str, name: str) -> None:
        """End a lost run's session if it survived the restart; a pod the restart rolled holds it
        no more."""
        try:
            await self._sessions.stop(env_id, name)
        except ProblemException as exc:
            if exc.problem.type in (ProblemType.not_found, ProblemType.conflict):
                logger.info(
                    "timer %s: the lost run's session %s/%s is gone: %s",
                    timer_id,
                    env_id,
                    name,
                    exc.problem.title,
                )
                return
            logger.warning(
                "timer %s: the lost run's session %s/%s could not be ended: %s",
                timer_id,
                env_id,
                name,
                exc.problem.title,
            )
            return
        logger.info("timer %s: ended the lost run's session %s/%s", timer_id, env_id, name)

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

    def _release(self, claim: _Claim) -> None:
        for env_id in [env for env, holder in self._claims.items() if holder is claim]:
            del self._claims[env_id]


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


async def _logged(work: Awaitable[object], message: str, *args: object) -> None:
    """Await ``work``; an error it raises is logged with its traceback and goes no further."""
    try:
        await work
    except Exception:  # noqa: BLE001 — the caller's next step runs regardless
        logger.exception(message, *args)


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
