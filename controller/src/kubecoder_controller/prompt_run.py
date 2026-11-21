"""The prompt run: one prompt sent as one headless turn in the first available environment of a
project. Timers run through it (``timer_scheduler.py``); it holds no timer state.

:meth:`PromptRunner.run` takes a :class:`RunRequest` — a repo, a prompt, a model and a reasoning
effort — and a label naming the run in log lines and in another run's judged detail. A run then:

1. **picks** an environment. Candidates are the project's environments no client manages, matched
   by slug, in the shared visible-name order; the pick is the first one available. An environment
   is available when it is ``running`` in normal mode, has no lifecycle job in flight and no setup
   running, is claimed by no other run, and a live read of its worker's sessions finds none
   working. A project with no candidate gives ``skipped / no-environment``.
2. **starts** one when none is available: the first ``stopped`` candidate, in the same order, in
   normal mode with no recorded error and claimed by no other run. The run holds for it to settle,
   then reads it live again. With no such candidate the run is ``skipped / in-use``, naming every
   environment it judged and why; the start refused admission is ``skipped / no-capacity``; a start
   that does not settle is ``failed / start``; an environment taken meanwhile is
   ``skipped / in-use``.

   **A scheduled run waits for a slot** (slice 240) when ``timers.queueMinutes`` is above 0 and its
   start is refused admission: it holds no claim and not the pick lock, and every
   :data:`QUEUE_POLL` seconds until the wait runs out it picks or starts afresh. A project
   environment that has come available serves it at once. Waiting runs claim a freed slot first in,
   first out: a run with a stopped candidate to start does not start it while a run waiting longer
   has one too, and a scheduled run that would start one while such a run waits joins the back of
   the queue instead. A capacity-exempt candidate holds no slot, so a run starting one gives way to
   no waiting run, and no waiting run gives way to it. A run whose wait runs out is
   ``skipped / no-capacity``. A run now and a prompt run never wait.

   **A scheduled run whose timer is deleted** before one of its attempts, the first included, ends
   ``skipped / no-capacity`` at that attempt, ahead of its pick: it starts nothing and sends
   nothing, and no run behind it in the queue gives way to it meanwhile. A run past its pick is not
   touched.
3. **drives** a headless session there: create it with the request's ``model`` /
   ``reasoningEffort``, send the prompt, and read the response stream to its terminal result,
   reopening the stream when it ends short of one. ``timers.runTimeoutMinutes`` bounds the turn
   from the send; on expiry the turn is interrupted. The session is ended in every outcome that
   created one, after its conversation id and its whole condensed log are read. Each read is best
   effort: one that fails leaves its value ``None`` and changes neither the outcome nor its reason.
4. **stops** an environment the run started, in every outcome after the start (the guarded stop).
   It holds, on the wait's default budget, until no lifecycle job on the environment is pending and
   it has come up or come to rest, then stops it unless it is ``stopped``, ``error`` or
   ``deleting``, another run claims it, or a live read finds a session other than the run's own
   working. One still coming up when the hold runs out is stopped.

   **An environment whose live pod carries the overflow lease** (slice 240) gets the forced stop
   instead, at the end of every run that reached it — picked or started, by any kind of run: the
   lease is the pod's, not the run's. After the same hold it is stopped whatever its sessions, in
   ``error`` too, unless it is ``stopped``, ``stopping`` or ``deleting`` or another run claims it —
   that run's end stops it. A live read just before the stop names every session but the run's
   own, which the stop ends; a read that fails holds nothing back. The stop lands on the timer the
   lease names as its ``lastForcedStop`` (``record_forced_stop``); a stop that fails records
   nothing, and the lease stays on the pod for the next run's end there.

The run reports how far it has got as it goes (:class:`RunReached`): the environment it picked or
started, then the session it created; a run that waits for a slot reports that first
(:class:`RunQueued`). It answers how it ended (:data:`RunEnd`).

**A run that raises** outside the endings above is settled from how far it got: its session is
ended if it created one, the environment it reached gets its stop as in step 4, and it ends
``failed / controller-error`` with the environment and session it reached. Each of those steps
that raises is logged and the next still runs.

**A run's claim.** From its pick until the run is done with the environment, the run holds a claim
on it that every other pick honours, whatever the worker reports: a freshly created headless
session reads idle until its prompt is sent, so a live read alone would let two runs take one
environment. Picks are serialised, so runs pick in the order they were started. An environment a
run is starting is claimed too: a start re-submits a bring-up for any environment not yet
``running``, so the claim is what keeps a second run from starting it again.

**A run lost to a controller restart** is its owner's to find; the runner gives it the cleanup:
:meth:`PromptRunner.end_lost_session` and :meth:`PromptRunner.lost_run_stop`. **The boot pass**
(:meth:`PromptRunner.recover`) runs every owner's pass over the runs a previous controller left in
flight, and no run picks before it is done: a pass claims each environment a lost run started, and
a pick made earlier could take it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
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
    HeadlessSendRequest,
    LogEvent,
    MessageEvent,
    ProblemType,
    ResultEvent,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerJudgedEnvironment,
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
from .timers import project_slug

logger = logging.getLogger(__name__)

# The most of a run's result text an outcome keeps, in UTF-8 bytes. A longer text keeps its tail,
# behind the mark.
RESULT_LIMIT_BYTES = 4096
CLAMP_MARK = "…"

# Seconds between a response stream ending short of the turn's result and its reopening.
REOPEN_DELAY = 1.0

# Seconds between the attempts of a run waiting for an environment slot.
QUEUE_POLL = 30.0

_SKIP_REASONS = (
    TimerFailureReason.in_use,
    TimerFailureReason.no_environment,
    TimerFailureReason.no_capacity,
)

# The statuses the guarded stop leaves an environment in: nothing to stop, or, for `error`, the
# evidence the operator reads.
_LEFT_AS_IT_IS = frozenset({EnvStatus.stopped, EnvStatus.error, EnvStatus.deleting})

# The statuses the forced stop leaves an environment in: something else has already stopped it.
_ALREADY_STOPPING = frozenset({EnvStatus.stopped, EnvStatus.stopping, EnvStatus.deleting})

_JOB_IN_FLIGHT = {
    JobKind.bringup: "a bring-up is in flight",
    JobKind.teardown: "a teardown is in flight",
}


@dataclass(frozen=True)
class RunRequest:
    """What a run is asked. ``model`` / ``reasoning_effort`` ``None`` is the engine's default."""

    repo: str  # owner/Name; environments match it by slug
    prompt: str
    model: str | None
    reasoning_effort: str | None
    # The timer whose scheduled firing this run is, else ``None``: only such a run may start its
    # environment on an overflow slot above the node's cap (slice 240).
    scheduled_timer: str | None


@dataclass(frozen=True)
class RunReached:
    """How far a run in flight has got: the environment it picked or started, and the session it
    created there, once it has."""

    env_id: str
    started_environment: bool  # the run started env_id, which makes it the run's to stop again
    session_name: str | None


@dataclass(frozen=True)
class RunQueued:
    """A scheduled run found no environment slot and waits for one until ``until``."""

    until: datetime


@dataclass(frozen=True)
class RunSuccess:
    """A run whose turn completed without error."""

    ended_at: datetime
    env_id: str
    session_name: str
    result: str  # the turn's final text, clamped
    conversation_id: str | None = None  # None when it could not be read
    log: list[str] | None = None  # the session's condensed log; None when it could not be read


@dataclass(frozen=True)
class RunFailure:
    """A run that was skipped or failed."""

    ended_at: datetime
    reason: TimerFailureReason
    env_id: str | None = None
    session_name: str | None = None  # None when the run never created a session
    result: str | None = None  # the turn's final text, clamped; None when there was none
    judged: list[TimerJudgedEnvironment] = field(default_factory=list)
    conversation_id: str | None = None  # None with no session, or when it could not be read
    log: list[str] | None = None  # None with no session, or when it could not be read

    @property
    def outcome(self) -> TimerFailureOutcome:
        if self.reason in _SKIP_REASONS:
            return TimerFailureOutcome.skipped
        return TimerFailureOutcome.failed


RunEnd = RunSuccess | RunFailure


def outcome_record(
    end: RunEnd, *, scheduled_for: datetime, started_at: datetime
) -> TimerSuccess | TimerFailure:
    """The outcome record of a run ended as ``end`` — a timer's ``lastSuccess`` / ``lastFailure``,
    a standalone run's delivered outcome."""
    if isinstance(end, RunSuccess):
        return TimerSuccess(
            scheduled_for=scheduled_for,
            started_at=started_at,
            ended_at=end.ended_at,
            env_id=end.env_id,
            session_name=end.session_name,
            result=end.result,
            conversation_id=end.conversation_id,
        )
    return TimerFailure(
        scheduled_for=scheduled_for,
        started_at=started_at,
        ended_at=end.ended_at,
        outcome=end.outcome,
        reason=end.reason,
        env_id=end.env_id,
        session_name=end.session_name,
        result=end.result,
        judged=end.judged,
        conversation_id=end.conversation_id,
    )


Report = Callable[[RunReached | RunQueued], Awaitable[None]]


class _Claim:
    """One run's hold on the environment it picked or started. Compared by identity."""

    def __init__(self, label: str) -> None:
        self.label = label


class _Run:
    """One run in flight: what it was asked, its claim, and how far it got — what a run that
    raised is settled from."""

    def __init__(self, request: RunRequest, label: str, report: Report) -> None:
        self.request = request
        self.label = label
        self.claim = _Claim(label)
        self._report = report
        self.env_id: str | None = None
        self.started_environment = False
        self.session_name: str | None = None
        self.session_open = False  # the session exists and has not been ended
        self.stop_owed = False  # the run reached env_id and its stop (_end_stop) has not returned
        self.conversation_id: str | None = None
        self.log: list[str] | None = None
        # Its last attempt found a stopped candidate to start that would hold a slot — one not
        # capacity-exempt: a waiting run that does holds every run behind it in the queue back from
        # starting one, and only such a run gives way to it.
        self.wants_slot = False

    async def reached(self) -> None:
        assert self.env_id is not None
        await self._report(RunReached(self.env_id, self.started_environment, self.session_name))

    async def queued(self, until: datetime) -> None:
        await self._report(RunQueued(until))


def clamp_result(text: str) -> str:
    """``text`` within :data:`RESULT_LIMIT_BYTES`, keeping its tail when it is longer."""
    raw = text.encode()
    if len(raw) <= RESULT_LIMIT_BYTES:
        return text
    keep = RESULT_LIMIT_BYTES - len(CLAMP_MARK.encode())
    return CLAMP_MARK + raw[-keep:].decode("utf-8", "ignore")


class PromptRunner:
    """Runs one prompt per :meth:`run`, holding every run's environment claim."""

    def __init__(
        self,
        env_store: EnvironmentStore,
        metadata_store: MetadataStore,
        env_service: EnvironmentService,
        env_waiter: EnvWaitService,
        sessions: SessionService,
        record_forced_stop: Callable[[str, TimerForcedStop], None],
        timer_exists: Callable[[str], bool],
        *,
        run_timeout: timedelta,
        queue: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reopen_delay: float = REOPEN_DELAY,
        queue_poll: float = QUEUE_POLL,
    ) -> None:
        self._envs = env_store
        self._meta = metadata_store
        self._env_service = env_service
        self._waiter = env_waiter
        self._sessions = sessions
        self._record_forced_stop = record_forced_stop  # (timer id, record); blocking
        self._timer_exists = timer_exists  # (timer id); an in-memory read, safe on the loop
        self._run_timeout = run_timeout
        self._queue = queue  # how long a scheduled run waits for a slot
        self._clock = clock
        self._reopen_delay = reopen_delay
        self._queue_poll = queue_poll
        # env id → the claim of the run that holds it. Touched on the event loop only.
        self._claims: dict[str, _Claim] = {}
        # The runs waiting for a slot, longest-waiting first. Touched on the event loop only.
        self._waiting: list[_Run] = []
        self._pick_lock = asyncio.Lock()
        self._recovered = asyncio.Event()

    async def recover(self, *passes: Callable[[], Awaitable[object]]) -> None:
        """The boot pass: each owner's pass over the runs a previous controller left in flight, in
        turn; then runs may pick. A pass that raises is logged, and the next still runs."""
        try:
            for recover in passes:
                await logged(recover(), "a boot pass over lost runs raised")
        finally:
            self._recovered.set()

    async def run(self, request: RunRequest, label: str, report: Report) -> RunEnd:
        """Run ``request`` to its end, once the boot pass is done, calling ``report`` each time the
        run gets further. A ``report`` that raises is a run that raises. Cancellation ends nothing
        the run began."""
        await self._recovered.wait()
        run = _Run(request, label, report)
        try:
            end = await self._execute(run)
        except Exception:  # noqa: BLE001 — one run's fault must not reach its owner
            logger.exception("%s: the run raised an error it does not handle", label)
            end = await self._settle_raised(run)
        finally:
            self._release(run.claim)
            self._dequeue(run)
        end = replace(end, conversation_id=run.conversation_id, log=run.log)
        log_end(label, end)
        return end

    async def end_lost_session(self, label: str, env_id: str, name: str) -> None:
        """End the session of a run a controller restart lost, if it survived the restart; a pod
        the restart rolled holds it no more."""
        try:
            await self._sessions.stop(env_id, name)
        except ProblemException as exc:
            if exc.problem.type in (ProblemType.not_found, ProblemType.conflict):
                logger.info(
                    "%s: the lost run's session %s/%s is gone: %s",
                    label,
                    env_id,
                    name,
                    exc.problem.title,
                )
                return
            logger.warning(
                "%s: the lost run's session %s/%s could not be ended: %s",
                label,
                env_id,
                name,
                exc.problem.title,
            )
            return
        logger.info("%s: ended the lost run's session %s/%s", label, env_id, name)

    def lost_run_stop(
        self, label: str, env_id: str, own_session: str | None
    ) -> Coroutine[None, None, None]:
        """Claim ``env_id``, which a run a controller restart lost had started, and answer its
        guarded stop, which releases the claim once it is done. The claim is taken on the call, not
        when the stop is awaited."""
        claim = _Claim(label)
        self._claims[env_id] = claim
        return self._stop_lost(claim, env_id, own_session)

    async def _stop_lost(self, claim: _Claim, env_id: str, own_session: str | None) -> None:
        try:
            await self._guarded_stop(claim, env_id, own_session)
        except Exception:  # noqa: BLE001 — one run's fault must not reach its owner
            logger.exception("%s: the lost run's guarded stop raised", claim.label)
        finally:
            self._release(claim)

    async def _settle_raised(self, run: _Run) -> RunFailure:
        """End a run that raised outside the endings it maps: end its session, give the environment
        it reached its stop, and end it ``failed / controller-error``."""
        env_id, name = run.env_id, run.session_name
        if run.session_open:
            await logged(self._close(run), "%s: ending the run's session raised", run.label)
        if run.stop_owed:
            await logged(self._end_stop(run, name), "%s: the run's stop raised", run.label)
        return self._failure(TimerFailureReason.controller_error, env_id=env_id, session_name=name)

    async def _execute(self, run: _Run) -> RunEnd:
        deadline: float | None = None  # the loop time the run's wait runs out, once it waits
        while True:
            async with self._pick_lock:
                if self._timer_deleted(run):
                    logger.info("%s: timer deleted while waiting; ends unstarted", run.label)
                    return self._failure(TimerFailureReason.no_capacity)
                candidates = await anyio.to_thread.run_sync(self._candidates, run.request.repo)
                if not candidates:
                    return self._failure(TimerFailureReason.no_environment)
                env_id, judged = await self._pick(run.claim, candidates)
                to_start = None
                if env_id is None:
                    stopped = await self._pick_stopped(run.claim, candidates)
                    to_start = None if stopped is None else stopped.env_id
                    run.wants_slot = (
                        stopped is not None and not stopped.capabilities.capacity_exempt.enabled
                    )
                    if run.wants_slot and self._behind(run):
                        self._release(run.claim)
                        to_start = None
            if env_id is not None:
                self._dequeue(run)
                return await self._picked(run, env_id)
            if to_start is not None:
                end = await self._start(run, to_start, judged)
                if end is not None:
                    return end
                self._release(run.claim)
                if not self._waits(run):
                    return self._failure(TimerFailureReason.no_capacity, judged=judged)
            elif not run.wants_slot and deadline is None:
                return self._failure(TimerFailureReason.in_use, judged=judged)
            if deadline is None:
                deadline = await self._enqueue(run)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return self._failure(TimerFailureReason.no_capacity, judged=judged)
            await asyncio.sleep(min(self._queue_poll, remaining))

    def _waits(self, run: _Run) -> bool:
        """Whether ``run`` waits for a slot its start is refused: a scheduled run, with a wait
        configured."""
        return run.request.scheduled_timer is not None and self._queue > timedelta(0)

    def _behind(self, run: _Run) -> bool:
        """Whether ``run``, one that waits, must leave a slot to a run waiting longer that wants
        one too."""
        if not self._waits(run):
            return False
        for other in self._waiting:
            if other is run:
                return False
            if other.wants_slot and not self._timer_deleted(other):
                return True
        return False

    def _timer_deleted(self, run: _Run) -> bool:
        """Whether ``run`` is a scheduled run whose timer has been deleted."""
        timer_id = run.request.scheduled_timer
        return timer_id is not None and not self._timer_exists(timer_id)

    async def _enqueue(self, run: _Run) -> float:
        """Put ``run`` at the back of the queue and report it waiting; the loop time its wait runs
        out."""
        self._waiting.append(run)
        until = self._clock() + self._queue
        logger.info(
            "%s: no environment slot is free; the run waits for one until %s",
            run.label,
            until.isoformat(),
        )
        await run.queued(until)
        return asyncio.get_running_loop().time() + self._queue.total_seconds()

    def _dequeue(self, run: _Run) -> None:
        if run in self._waiting:
            self._waiting.remove(run)

    async def _picked(self, run: _Run, env_id: str) -> RunEnd:
        run.env_id = env_id
        run.stop_owed = True
        await run.reached()
        end = await self._drive(run)
        await self._end_stop(run, end.session_name)
        return end

    def _candidates(self, repo: str) -> list[Environment]:
        """The project's environments no client manages (slice 250), in visible-name order: the
        display name, else the env id."""
        slug = project_slug(repo)
        envs = [
            env
            for env in self._envs.list().items
            if project_slug(env.repo) == slug and env.managed_by is None
        ]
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

    async def _pick_stopped(
        self, claim: _Claim, candidates: Sequence[Environment]
    ) -> Environment | None:
        """Claim the first candidate ``claim``'s run may start: ``stopped``, in normal mode, with no
        recorded error, and claimed by no other run. That candidate, else ``None``."""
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
            return env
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
        return f"taken by the run of {holder.label}"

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
        self, run: _Run, env_id: str, judged: list[TimerJudgedEnvironment]
    ) -> RunEnd | None:
        """Start ``env_id`` for the run and, once it has settled, drive the run there; ``None``
        when admission refused the start. Whatever follows the start, the run ends in
        :meth:`_end_stop`."""
        try:
            starting = await anyio.to_thread.run_sync(
                partial(
                    self._env_service.start,
                    env_id,
                    overflow_timer=run.request.scheduled_timer,
                )
            )
        except ProblemException as exc:
            if exc.problem.type == ProblemType.admission_blocked:
                return None
            return self._start_failed(env_id, exc.problem.title)
        self._dequeue(run)
        logger.info("%s: starting %s for its run", run.label, env_id)
        run.env_id = env_id
        run.started_environment = True
        run.stop_owed = True
        await run.reached()
        end = await self._on_started(run, starting, judged)
        await self._end_stop(run, end.session_name)
        return end

    async def _on_started(
        self, run: _Run, starting: Environment, judged: list[TimerJudgedEnvironment]
    ) -> RunEnd:
        env_id = starting.env_id
        held = await self._waiter.hold(
            env_id, starting, EnvWait.settled, DEFAULT_WAIT_MS, anchored=True
        )
        if held.outcome is not EnvWaitOutcome.answered:
            minutes = DEFAULT_WAIT_MS // 60_000
            return self._start_failed(
                env_id, f"not settled {minutes} minutes after its start ({held.env.status})"
            )
        if held.env.status is not EnvStatus.running:
            return self._start_failed(env_id, f"{held.env.status} after its start")
        detail = self._unavailable(held.env, run.claim) or await self._working(env_id)
        if detail is not None:
            # The started environment keeps its place among the judged, with its new verdict.
            after = TimerJudgedEnvironment(env_id=env_id, detail=f"after its start: {detail}")
            rejudged = [after if j.env_id == env_id else j for j in judged]
            return self._failure(TimerFailureReason.in_use, env_id=env_id, judged=rejudged)
        return await self._drive(run)

    def _start_failed(self, env_id: str, detail: str) -> RunFailure:
        return self._failure(
            TimerFailureReason.start,
            env_id=env_id,
            judged=[TimerJudgedEnvironment(env_id=env_id, detail=detail)],
        )

    async def _end_stop(self, run: _Run, own_session: str | None) -> None:
        """The run's end on the environment it reached: the forced stop when its live pod carries
        the overflow lease, else the guarded stop of one the run started; nothing for an unleased
        one it picked."""
        env_id = run.env_id
        assert env_id is not None
        if run.started_environment or self._lease(env_id) is not None:
            env = await self._at_rest(env_id)
            if env is not None:
                lease = self._lease(env_id)
                if lease is not None:
                    await self._forced_stop(run.claim, env, lease, own_session)
                elif run.started_environment:
                    await self._guard(run.claim, env, own_session)
        run.stop_owed = False

    def _lease(self, env_id: str) -> str | None:
        """The timer whose overflow lease ``env_id``'s pod carries, alive or a corpse; else
        ``None``."""
        pod = self._envs.live_pod(env_id)
        return None if pod is None else pod.overflow_lease

    async def _forced_stop(
        self, claim: _Claim, env: Environment, timer_id: str, own_session: str | None
    ) -> None:
        """Stop ``env``, on timer ``timer_id``'s overflow lease, whatever its sessions, and record
        the stop on that timer — unless it is already stopping or another run's claim holds it."""
        env_id, label = env.env_id, claim.label
        detail = (
            f"it is {env.status}" if env.status in _ALREADY_STOPPING else None
        ) or self._claimed_by_another(env_id, claim)
        if detail is not None:
            logger.info(
                "%s: %s, on the overflow lease of timer %s, is not stopped: %s",
                label,
                env_id,
                timer_id,
                detail,
            )
            return
        ended = await self._others(env_id, own_session)
        try:
            await anyio.to_thread.run_sync(self._env_service.stop, env_id)
        except ProblemException as exc:
            logger.warning(
                "%s: %s, on the overflow lease of timer %s, could not be stopped: %s",
                label,
                env_id,
                timer_id,
                exc.problem.title,
            )
            return
        logger.info(
            "%s: stopped %s, on the overflow lease of timer %s; sessions ended: %s",
            label,
            env_id,
            timer_id,
            "could not be listed" if ended is None else ", ".join(ended) or "none",
        )
        record = TimerForcedStop(stopped_at=self._clock(), env_id=env_id, sessions_ended=ended)
        await logged(
            anyio.to_thread.run_sync(self._record_forced_stop, timer_id, record),
            "%s: the forced stop of %s could not be recorded on timer %s",
            label,
            env_id,
            timer_id,
        )

    async def _others(self, env_id: str, own_session: str | None) -> list[str] | None:
        """The live read: every session of ``env_id`` but ``own_session``, else ``None`` when it
        could not be listed."""
        try:
            listing = await self._sessions.list(env_id)
        except ProblemException as exc:
            logger.info("the sessions of %s could not be listed: %s", env_id, exc.problem.title)
            return None
        return [session.name for session in listing.sessions if session.name != own_session]

    async def _guarded_stop(self, claim: _Claim, env_id: str, own_session: str | None) -> None:
        """:meth:`_guard` of ``env_id`` after :meth:`_at_rest`'s hold."""
        env = await self._at_rest(env_id)
        if env is not None:
            await self._guard(claim, env, own_session)

    async def _guard(self, claim: _Claim, env: Environment, own_session: str | None) -> None:
        """Stop ``env``, which ``claim``'s run started, unless it is ``stopped``, ``error`` or
        ``deleting``, or something else is using it: another run's claim, or — on a live read of a
        ``running`` one — a working session other than ``own_session``. An environment the read
        cannot reach is left as it is; one still coming up is stopped."""
        env_id, label = env.env_id, claim.label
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
            logger.info("%s: %s, which its run started, is not stopped: %s", label, env_id, detail)
            return
        try:
            await anyio.to_thread.run_sync(self._env_service.stop, env_id)
        except ProblemException as exc:
            logger.warning(
                "%s: %s, which its run started, could not be stopped: %s",
                label,
                env_id,
                exc.problem.title,
            )
            return
        logger.info("%s: stopped %s, which its run started", label, env_id)

    async def _at_rest(self, env_id: str) -> Environment | None:
        """``env_id`` once no lifecycle job on it is pending and it reads ``running``,
        ``stopped``, ``error`` or ``deleting``, or as it stands when the wait's default budget runs
        out first; ``None`` when it is gone. The run's end waits on this hold, and an environment
        can read ``starting`` indefinitely (a stuck image pull)."""
        env = await anyio.to_thread.run_sync(self._envs.get, env_id)
        if env is None:
            return None
        held = await self._waiter.hold(env_id, env, EnvWait.ready, DEFAULT_WAIT_MS, anchored=True)
        if held.outcome is not EnvWaitOutcome.answered:
            logger.info("%s is not at rest after the hold (%s)", env_id, held.env.status)
        return held.env

    async def _drive(self, run: _Run) -> RunEnd:
        env_id = run.env_id
        assert env_id is not None
        request = HeadlessCreateRequest(
            model=run.request.model, reasoning_effort=run.request.reasoning_effort
        )
        try:
            session = await self._sessions.create_headless(env_id, request)
        except ProblemException as exc:
            return self._failure(_problem_reason(run.label, exc), env_id=env_id)
        name = session.name
        run.session_name = name
        run.session_open = True
        await run.reached()
        result: ResultEvent | None = None
        reason: TimerFailureReason | None = None
        try:
            result = await self._turn(run.label, env_id, name, run.request.prompt)
        except TimeoutError:
            await self._interrupt(run.label, env_id, name)
            reason = TimerFailureReason.timeout
        except ProblemException as exc:
            reason = _problem_reason(run.label, exc)
        await self._close(run)
        if result is None:
            assert reason is not None
            return self._failure(reason, env_id=env_id, session_name=name)
        text = clamp_result(result.result or "")
        if result.is_error or result.interrupted:
            return self._failure(
                TimerFailureReason.turn_error,
                env_id=env_id,
                session_name=name,
                result=text or None,
            )
        return RunSuccess(ended_at=self._clock(), env_id=env_id, session_name=name, result=text)

    async def _turn(self, label: str, env_id: str, name: str, prompt: str) -> ResultEvent:
        """Send ``prompt`` and read the response stream to the turn's result, within the run
        timeout."""
        async with asyncio.timeout(self._run_timeout.total_seconds()):
            await self._sessions.send(env_id, name, HeadlessSendRequest(message=prompt))
            offset: int | None = None
            while True:
                stream = await self._sessions.response(env_id, name, None, offset, None)
                result, offset = await _read_result(label, stream, offset)
                if result is not None:
                    return result
                logger.info(
                    "%s: the response stream of %s/%s ended short of the turn's result; "
                    "reopening it",
                    label,
                    env_id,
                    name,
                )
                await asyncio.sleep(self._reopen_delay)

    async def _interrupt(self, label: str, env_id: str, name: str) -> None:
        try:
            await self._sessions.interrupt(env_id, name)
        except ProblemException as exc:
            logger.warning(
                "%s: the timed-out turn of %s/%s could not be interrupted: %s",
                label,
                env_id,
                name,
                exc.problem.title,
            )

    async def _close(self, run: _Run) -> None:
        """Read the run's session's conversation id and whole condensed log, then end the
        session."""
        env_id, name = run.env_id, run.session_name
        assert env_id is not None and name is not None
        run.conversation_id = await _best_effort(
            run.label, "conversation id", self._conversation_id(env_id, name)
        )
        run.log = await _best_effort(run.label, "condensed log", self._log(env_id, name))
        await self._end(run.label, env_id, name)
        run.session_open = False

    async def _conversation_id(self, env_id: str, name: str) -> str | None:
        # The worker answers an empty id until the session's first turn mints one.
        return (await self._sessions.status(env_id, name, None)).session_id or None

    async def _log(self, env_id: str, name: str) -> list[str]:
        # With neither head nor tail, the worker answers every line.
        return (await self._sessions.get_log(env_id, name, None, None)).lines

    async def _end(self, label: str, env_id: str, name: str) -> None:
        try:
            await self._sessions.stop(env_id, name)
        except ProblemException as exc:
            logger.warning(
                "%s: session %s/%s could not be ended: %s",
                label,
                env_id,
                name,
                exc.problem.title,
            )

    def _failure(
        self,
        reason: TimerFailureReason,
        *,
        env_id: str | None = None,
        session_name: str | None = None,
        result: str | None = None,
        judged: list[TimerJudgedEnvironment] | None = None,
    ) -> RunFailure:
        return RunFailure(
            ended_at=self._clock(),
            reason=reason,
            env_id=env_id,
            session_name=session_name,
            result=result,
            judged=judged or [],
        )

    def _release(self, claim: _Claim) -> None:
        for env_id in [env for env, holder in self._claims.items() if holder is claim]:
            del self._claims[env_id]


async def _read_result(
    label: str, stream: AsyncGenerator[bytes], offset: int | None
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
                        elif event == "message":
                            offset = MessageEvent.model_validate_json(data).offset
                        event, data = None, ""
        except httpx.TransportError as exc:
            logger.info("%s: the response stream dropped: %r", label, exc)
    return None, offset


async def _best_effort[T](label: str, what: str, read: Awaitable[T]) -> T | None:
    """``read``'s answer, else ``None`` — logged — when it fails: a run's reads never change how it
    ends."""
    try:
        return await read
    except ProblemException as exc:
        logger.warning("%s: the session's %s could not be read: %s", label, what, exc.problem.title)
    except Exception:  # noqa: BLE001 — the run's outcome stands regardless
        logger.exception("%s: reading the session's %s raised", label, what)
    return None


async def logged(work: Awaitable[object], message: str, *args: object) -> None:
    """Await ``work``; an error it raises is logged with its traceback and goes no further."""
    try:
        await work
    except Exception:  # noqa: BLE001 — the caller's next step runs regardless
        logger.exception(message, *args)


def _problem_reason(label: str, exc: ProblemException) -> TimerFailureReason:
    """The reason a refused session call gives a run: ``worker-unreachable`` when the worker did
    not answer or its environment stopped under the run, ``turn-error`` for any other refusal."""
    logger.warning("%s: a session call of its run was refused: %s", label, exc.problem)
    if exc.problem.type in (ProblemType.worker_unreachable, ProblemType.conflict):
        return TimerFailureReason.worker_unreachable
    return TimerFailureReason.turn_error


def log_end(label: str, end: RunEnd) -> None:
    """Log how a run ended: a success and a skip at Info, a failure at Warning."""
    if isinstance(end, RunSuccess):
        logger.info("%s: run succeeded in %s (%s)", label, end.env_id, end.session_name)
        return
    judged = "; ".join(f"{j.env_id}: {j.detail}" for j in end.judged)
    log = logger.info if end.outcome is TimerFailureOutcome.skipped else logger.warning
    log(
        "%s: run %s / %s%s",
        label,
        end.outcome,
        end.reason,
        f" — judged {judged}" if judged else "",
    )
