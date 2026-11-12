"""Timer MCP tools — the per-project scheduled prompts, managed across every project.

list / get / create / delete / run-now, and a run's log, each over the operator's surface-①
``/timers`` routes; ``run_prompt`` runs one prompt as a timer's run is, over ``/prompt-runs``. A
timer and a prompt run belong to a project, named by its ``repo``, never to an environment: each run
picks one of the project's environments, so no tool here takes an ``env`` (D153's second exception
class, ``docs/tool-surface.md``). Replies follow D265: ``get_timer`` returns the contracts
``Timer``, ``get_timer_log`` a run's whole log, ``list_timers`` headline rows, and each operation
its own result. A timer run's outcome is read back with ``get_timer`` and its log with
``get_timer_log``; a prompt run's reaches its caller only through its webhook. The family never
subscribes.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from kubecoder_contracts import CreatePromptRunRequest, CreateTimerRequest, Timer, TimerLogRecord

from ..context import AdapterContext
from .errors import call_controller

TimerId = Annotated[
    str,
    Field(description="The timer's id — a `list_timers` row's `timer_id`, or `create_timer`'s."),
]


# --- reply shapes (D265) ------------------------------------------------------------------


class TimerOutcome(StrEnum):
    """How a timer's last run ended: its last success, or its last failure's outcome."""

    succeeded = "succeeded"
    skipped = "skipped"
    failed = "failed"


class TimerRow(BaseModel):
    """One ``list_timers`` headline. ``last_run_at`` / ``last_outcome`` come from the more recent
    of the timer's last success and last failure — ``None`` on a timer that has never run.
    ``failed_runs``, ``retry_at`` and ``in_error`` are the ``Timer``'s own, a one-off's retries."""

    timer_id: str
    title: str
    repo: str
    schedule: str
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_outcome: TimerOutcome | None
    failed_runs: int | None
    retry_at: datetime | None
    in_error: bool


class CreatedTimer(BaseModel):
    timer_id: str
    next_run_at: datetime | None


class StartedPromptRun(BaseModel):
    run_id: str


class TimerRunLog(BaseModel):
    """The ``get_timer_log`` read — the run's condensed lines joined into one text blob, ``None``
    when the run left no log."""

    record: TimerLogRecord
    started_at: datetime
    ended_at: datetime
    text: str | None


def _schedule(timer: Timer) -> str:
    if timer.cron is not None:
        return f"cron {timer.cron}"
    assert timer.at is not None  # a Timer carries exactly one of `at` / `cron`
    return f"at {timer.at.isoformat()}"


def _row(timer: Timer) -> TimerRow:
    # A timer's runs never overlap, so the later start is the later run.
    runs: list[tuple[datetime, TimerOutcome]] = []
    if timer.last_success is not None:
        runs.append((timer.last_success.started_at, TimerOutcome.succeeded))
    if timer.last_failure is not None:
        failure = timer.last_failure
        runs.append((failure.started_at, TimerOutcome(failure.outcome.value)))
    last_run_at, last_outcome = max(runs, key=lambda run: run[0], default=(None, None))
    return TimerRow(
        timer_id=timer.timer_id,
        title=timer.title,
        repo=timer.repo,
        schedule=_schedule(timer),
        next_run_at=timer.next_run_at,
        last_run_at=last_run_at,
        last_outcome=last_outcome,
        failed_runs=timer.failed_runs,
        retry_at=timer.retry_at,
        in_error=timer.in_error,
    )


def register_timer_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the timer tool family onto ``mcp``, bound to ``context``'s default controller."""
    controller = context.controller

    @mcp.tool()
    async def list_timers(
        repo: Annotated[
            str | None,
            Field(description="Optional `owner/Name` repo filter: that project's timers alone."),
        ] = None,
    ) -> list[TimerRow]:
        """List the timers — prompts run on a schedule — of every project, or of one `repo`'s;
        headlines only. Each row is `{timer_id, title, repo, schedule, next_run_at, last_run_at,
        last_outcome, failed_runs, retry_at, in_error}`: `schedule` is `cron <expression>` or, for
        a one-off, `at <time>`; `last_run_at` and `last_outcome` (`succeeded`, `skipped` or
        `failed`) are the more recent of the timer's last success and last failure, null on a timer
        that has never run. A one-off whose scheduled run failed or was skipped is retried: while a
        retry is pending, `retry_at` is when it is due — `next_run_at` is that time too — and
        `failed_runs` is which retry it is, `1` for the first. `in_error` is true once the retries
        are used up: the one-off then runs only by `run_timer`. Until a scheduled run fails, and
        again once a run succeeds, the three are null, null and false, as on every cron timer. The
        prompt, the run in flight and each run's detail — why it was skipped or failed, where it
        ran, its result — are `get_timer`'s."""
        timers = await call_controller(controller.list_timers(repo))
        return [_row(timer) for timer in timers]

    @mcp.tool()
    async def get_timer(timer_id: TimerId) -> Timer:
        """Get one timer whole: its schedule and the `timezone` its cron is read in, the prompt,
        `model` / `reasoningEffort`, `nextRunAt`, the run in flight (`running`), and the last-run
        record split in two — `lastSuccess`, and `lastFailure`, whose `outcome` is `skipped` or
        `failed` with a `reason` and, for an `in-use` skip, each environment judged and why. A
        one-off's retries are `failedRuns`, its scheduled runs failed in a row, `retryAt`, when
        the pending retry is due, and `inError`, true once the retries are used up; null, null
        and false outside them and on a cron timer."""
        return await call_controller(controller.get_timer(timer_id))

    @mcp.tool()
    async def get_timer_log(
        timer_id: TimerId,
        record: Annotated[
            TimerLogRecord | None,
            Field(
                description="`success` for the run behind `lastSuccess`, `failure` for the one "
                "behind `lastFailure`. Absent ⇒ the later of the two: the timer's last run."
            ),
        ] = None,
    ) -> TimerRunLog:
        """Read the condensed activity log of a timer's last success or last failure, kept with
        the timer after the run's session is gone. Returns `{record, started_at, ended_at, text}`:
        `record` is `success` or `failure`, the two times name the run, and `text` is its whole
        log, the condensed lines joined by newlines — null when that run left none (a skip, a
        start that failed, a run lost to a controller restart, or a log that could not be read).
        A timer with no such run is a `not-found` tool error."""
        log = await call_controller(controller.get_timer_log(timer_id, record))
        return TimerRunLog(
            record=log.record,
            started_at=log.started_at,
            ended_at=log.ended_at,
            text="\n".join(log.lines) if log.lines is not None else None,
        )

    @mcp.tool()
    async def create_timer(
        repo: Annotated[
            str,
            Field(description="The `owner/Name` repo whose project the timer belongs to."),
        ],
        title: Annotated[str, Field(description="A short title, at most 64 characters.")],
        prompt: Annotated[str, Field(description="The prompt each run sends.")],
        at: Annotated[
            str | None,
            Field(
                description="A one-off run time: an RFC 3339 date-time with an offset, e.g. "
                "`2026-09-20T09:00:00+02:00`. Give this or `cron`, not both."
            ),
        ] = None,
        cron: Annotated[
            str | None,
            Field(
                description="A recurring schedule: a five-field cron expression (minute, hour, "
                "day of month, month, day of week), read in the deployment's timezone. Give this "
                "or `at`, not both."
            ),
        ] = None,
        model: Annotated[
            str | None,
            Field(
                description="Optional model for each run's session. Absent ⇒ none is passed, and "
                "Claude's own configuration in the environment decides."
            ),
        ] = None,
        reasoning_effort: Annotated[
            str | None,
            Field(
                description="Optional reasoning-effort level for each run's session. Absent ⇒ "
                "none is passed, and Claude's own configuration in the environment decides."
            ),
        ] = None,
    ) -> CreatedTimer:
        """Create a timer: a prompt run on a schedule as a headless session in one of the `repo`
        project's environments — the first one free when it falls due, or a stopped one started
        for it; a run with no environment to use is skipped. No environment of the project needs
        to exist. Give exactly one of `at` or `cron`. Returns `{timer_id, next_run_at}`;
        `get_timer` reads the rest. A refused field is a tool error naming it."""
        request = CreateTimerRequest(
            repo=repo,
            title=title,
            prompt=prompt,
            at=at,
            cron=cron,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        timer = await call_controller(controller.create_timer(request))
        return CreatedTimer(timer_id=timer.timer_id, next_run_at=timer.next_run_at)

    @mcp.tool()
    async def delete_timer(timer_id: TimerId) -> dict[str, str]:
        """Delete a timer, so none of its later runs happens. Returns `{}`; an unknown id is a
        `not-found` tool error."""
        await call_controller(controller.delete_timer(timer_id))
        return {}

    @mcp.tool()
    async def run_timer(timer_id: TimerId) -> dict[str, str]:
        """Run a timer once, now — the same pick of environment and turn as a scheduled run,
        leaving its schedule where it was, save that a run that succeeds ends a one-off's retries:
        a pending retry is cancelled and the error state left. Returns `{}` once the run is
        accepted; its outcome lands in `get_timer`'s `lastSuccess` or `lastFailure`. Refused with a
        `conflict` tool error while the timer's run is in flight."""
        await call_controller(controller.run_timer(timer_id))
        return {}

    @mcp.tool()
    async def run_prompt(
        repo: Annotated[
            str,
            Field(description="The `owner/Name` repo whose project runs the prompt."),
        ],
        prompt: Annotated[str, Field(description="The prompt the run sends.")],
        model: Annotated[
            str | None,
            Field(
                description="Optional model for the run's session. Absent ⇒ none is passed, and "
                "Claude's own configuration in the environment decides."
            ),
        ] = None,
        reasoning_effort: Annotated[
            str | None,
            Field(
                description="Optional reasoning-effort level for the run's session. Absent ⇒ none "
                "is passed, and Claude's own configuration in the environment decides."
            ),
        ] = None,
        webhook_url: Annotated[
            str | None,
            Field(
                description="Optional absolute `http` or `https` URL the run's outcome is POSTed "
                "to once the run has ended. Absent ⇒ the outcome is delivered nowhere."
            ),
        ] = None,
    ) -> StartedPromptRun:
        """Run a prompt once, now, exactly as a timer's run: a headless session in one of the
        `repo` project's environments — the first one free, or a stopped one started for it and
        stopped after; a run with no environment to use is skipped, never held. No environment of
        the project needs to exist. Returns `{run_id}` at once while the run carries on.

        The outcome arrives only by webhook: once the run has ended, `webhook_url` is POSTed
        `{runId, repo, success, failure, log}` — `runId` the id returned here, exactly one of
        `success` / `failure` set to the record a timer's `lastSuccess` / `lastFailure` would hold,
        and `log` the run's condensed log lines. Delivery is best effort: a failed attempt is
        retried for up to an hour, and a controller restart drops a pending delivery — a run in
        flight at the restart delivers nothing. No tool reads a run back, so a run without
        `webhook_url` reports to nobody. A refused field is a tool error naming it."""
        request = CreatePromptRunRequest(
            repo=repo,
            prompt=prompt,
            model=model,
            reasoning_effort=reasoning_effort,
            webhook_url=webhook_url,
        )
        accepted = await call_controller(controller.run_prompt(request))
        return StartedPromptRun(run_id=accepted.run_id)
