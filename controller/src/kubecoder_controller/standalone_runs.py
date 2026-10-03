"""Standalone prompt runs (slice 237): one prompt asked for through ``POST /prompt-runs`` and run as
a timer's run is — through the same :class:`PromptRunner`, its pick, claims, start, turn, session
end and guarded stop — with no timer around it.

:meth:`StandaloneRunService.start` validates the request as a timer's prompt is validated, gives
the run a random id, keeps the run's in-flight record on the share (``standalone_run_store.py``)
and starts the run as a task of its own, answering the id at once. The record follows the run as
it reports how far it got — the environment it picked or started, then its session — and is removed
once the run has fully ended, after its guarded stop. The run's outcome is logged; a run asked for
with a webhook URL then has its outcome and condensed log delivered there (``webhooks.py``).

**The standalone boot pass** (:meth:`StandaloneRunService.recover`) handles the runs a previous
controller left in flight — the records the share held when the service was built — as the timers'
boot pass handles a lost timer run: each record is removed, the run's session is ended if it
survived the restart, and an environment the run started is claimed and gets the guarded stop as a
task of its own. Nothing is delivered for a lost run. A step that raises for one lost run is logged,
and that run's later steps and every other lost run still run. It is one part of the boot pass
(:meth:`PromptRunner.recover`); a run asked for before that is done waits for it in the runner.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import UTC, datetime

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    CreatePromptRunRequest,
    ProblemType,
    PromptRunOutcome,
    TimerSuccess,
)

from .environment_service import require_repo_format
from .errors import ProblemException
from .prompt_run import (
    PromptRunner,
    RunEnd,
    RunQueued,
    RunReached,
    RunRequest,
    logged,
    outcome_record,
)
from .standalone_run_store import StandaloneRunStore, StoredRun
from .timers import default_when_empty, require_prompt
from .webhooks import WebhookSender

logger = logging.getLogger(__name__)

# 64 random bits: a receiver outlives controller restarts, so an id must not come round again.
RUN_ID_BYTES = 8


class StandaloneRunService:
    """Starts standalone runs, each a task, delivers their outcomes, and cleans up after the runs a
    restart lost."""

    def __init__(
        self,
        store: StandaloneRunStore,
        runner: PromptRunner,
        webhooks: WebhookSender,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._runner = runner
        self._webhooks = webhooks
        self._clock = clock
        self._tasks: set[asyncio.Task[None]] = set()
        # The runs a previous controller left in flight: nothing in this process has run yet.
        self._lost = store.in_flight()

    async def start(self, body: CreatePromptRunRequest) -> str:
        """Validate ``body``, keep the run's in-flight record and start the run; answers its id. The
        run itself waits for the boot pass."""
        require_repo_format(body.repo)
        require_prompt(body.prompt, "prompt")
        if body.webhook_url is not None:
            _require_webhook_url(body.webhook_url)
        request = RunRequest(
            repo=body.repo,
            prompt=body.prompt,
            model=default_when_empty(body.model),
            reasoning_effort=default_when_empty(body.reasoning_effort),
            scheduled_timer=None,
        )
        run = StoredRun(
            run_id=secrets.token_hex(RUN_ID_BYTES), repo=body.repo, asked_at=self._clock()
        )
        await anyio.to_thread.run_sync(self._store.write, run)
        logger.info("%s: a run was asked for %s", _label(run.run_id), run.repo)
        self._spawn(self._run(run, request, body.webhook_url), f"prompt-run-{run.run_id}")
        return run.run_id

    async def recover(self) -> list[asyncio.Task[None]]:
        """The standalone boot pass over the runs a previous controller left in flight. Answers the
        guarded stops it started."""
        lost, self._lost = self._lost, []
        stops: list[asyncio.Task[None]] = []
        for run in lost:
            label = _label(run.run_id)
            logger.warning(
                "%s: the run asked for %s at %s was lost to a controller restart",
                label,
                run.repo,
                run.asked_at.isoformat(),
            )
            await logged(
                anyio.to_thread.run_sync(self._store.remove, run.run_id),
                "%s: the lost run's in-flight record could not be removed",
                label,
            )
            if run.env_id is None:
                continue
            if run.session_name is not None:
                await logged(
                    self._runner.end_lost_session(label, run.env_id, run.session_name),
                    "%s: ending the lost run's session raised",
                    label,
                )
            if run.started_environment:
                stop = self._runner.lost_run_stop(label, run.env_id, run.session_name)
                stops.append(self._spawn(stop, f"prompt-run-stop-{run.run_id}"))
        return stops

    async def stop(self) -> None:
        """Cancel every run in flight and every guarded stop of the boot pass, then every delivery
        still pending. A cancelled run ends no session and delivers nothing, and its in-flight
        record stays for the next controller's boot pass."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await self._webhooks.stop()

    def _spawn(self, work: Coroutine[None, None, None], name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(work, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(self, run: StoredRun, request: RunRequest, webhook_url: str | None) -> None:
        label = _label(run.run_id)

        async def report(now: RunReached | RunQueued) -> None:
            nonlocal run
            # A prompt run names no scheduled timer, so it never waits for a slot.
            assert isinstance(now, RunReached)
            run = run.model_copy(
                update={
                    "env_id": now.env_id,
                    "started_environment": now.started_environment,
                    "session_name": now.session_name,
                }
            )
            await anyio.to_thread.run_sync(self._store.write, run)

        end = await self._runner.run(request, label, report)
        await logged(
            anyio.to_thread.run_sync(self._store.remove, run.run_id),
            "%s: the run's in-flight record could not be removed",
            label,
        )
        if webhook_url is not None:
            self._webhooks.deliver(label, webhook_url, _outcome(run, end))


def _outcome(run: StoredRun, end: RunEnd) -> PromptRunOutcome:
    """What a run's webhook is delivered: its outcome record, the timer's record shape with the
    moment the run was asked for as its schedule and start, and its condensed log."""
    record = outcome_record(end, scheduled_for=run.asked_at, started_at=run.asked_at)
    if isinstance(record, TimerSuccess):
        return PromptRunOutcome(run_id=run.run_id, repo=run.repo, success=record, log=end.log)
    return PromptRunOutcome(run_id=run.run_id, repo=run.repo, failure=record, log=end.log)


def _require_webhook_url(url: str) -> None:
    """Refuse ``422 validation-error`` unless ``url`` is an absolute ``http`` or ``https`` URL."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        parsed = None
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.host:
        raise ProblemException(
            422, ProblemType.validation_error, "webhookUrl must be an absolute http or https URL"
        )


def _label(run_id: str) -> str:
    """How a standalone run is named in log lines and in another run's judged detail."""
    return f"prompt run {run_id}"
