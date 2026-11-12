"""Timers — per-project scheduled prompts (slice 227): the surface-① management half.

A timer names its project by ``repo`` (``owner/Name``), and projects compare by
``slugify(repo)`` — the key an env-id is built from — so a case-different reference to the same
repository names the same project, and no environment needs to exist for a timer to be created.
The env-scoped route family names no repo: it resolves the project from the environment's own
record, and a timer of any other project is not found there.

``nextRunAt`` is computed on every read, never stored: the next occurrence after
``lastScheduledFor`` (the last occurrence consumed), else after ``createdAt``; a consumed one-off's
is its pending retry. ``cron`` is read in
the deployment's ``timezone``, resolved once at construction, and crosses a DST change as Vixie
cron does (:func:`_instants`); a name that does not resolve falls back to UTC with an error log
rather than refusing startup, and every read echoes the zone in effect.

Every change the store commits is pushed on the fleet stream's timer channel, each timer projected
as a read answers it: the service observes its store from construction on.

The scheduler (``timer_scheduler.py``) consumes due occurrences and writes run records through this
service: :meth:`TimerService.run_pass` marks a due timer's run started, :meth:`TimerService.run_now`
an extra one the operator asked for, and a run ends in :meth:`TimerService.finish`, which keeps the
run's condensed log beside its record; :meth:`TimerService.log` reads it back. A one-off whose
occurrence is consumed is kept :data:`ONE_OFF_RETENTION` from its last run, so its outcome stays
readable; then :meth:`TimerService.retire` deletes it, its logs with it.

**A one-off's scheduled run that fails or is skipped is retried** (slice 255): the write that lands
the failure (:func:`_end_run`) counts it in ``failedRuns`` and sets ``retryAt``
:data:`RETRY_DELAY` after the run ended, and the pass starts the retry as the one-off's next
occurrence, clearing ``retryAt`` in the write that starts it. The :data:`MAX_FAILED_RUNS`-th
failure sets no retry: the one-off is in the error state, where it is kept until a run now of it
succeeds or it is deleted. A run now never counts; one that succeeds ends the retries. A cron timer
has none: its next occurrence is its next chance.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

from kubecoder_contracts import (
    CreateEnvironmentTimerRequest,
    ProblemType,
    Timer,
    TimerFailure,
    TimerForcedStop,
    TimerLog,
    TimerLogRecord,
    TimerRunning,
    TimerSuccess,
)

from . import naming
from .environment_service import require_repo_format
from .errors import ProblemException
from .fleet_stream import FleetStreamHub
from .metadata import MetadataStore
from .rename_service import require_display_name
from .timer_store import StoredTimer, TimerStore, TimerStoreUnreadable, cron_expression

logger = logging.getLogger(__name__)

# A prompt is sent as one headless turn; the cap only bounds what the share and every read carry.
MAX_PROMPT_LENGTH = 65_536

TIMER_ID_BYTES = 4

ONE_OFF_RETENTION = timedelta(days=7)

# A one-off's failed scheduled run is retried this long after it ended, until this many of its
# scheduled runs have failed in a row: its `at` run and three retries.
RETRY_DELAY = timedelta(hours=1)
MAX_FAILED_RUNS = 4

# croniter's own bound between two matches. A cron whose matches all fall where the clock skips —
# a wildcard one such as `* 2 * 3 L0` in Europe/Amsterdam — has no occurrence.
SEARCH_HORIZON = timedelta(days=50 * 366)


def resolve_timezone(name: str) -> ZoneInfo:
    """``name`` as a zone, or UTC with an error log when it does not resolve: the config key is an
    unvalidated pass-through (``ControllerConfig.timezone``) and never refuses startup."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.error(
            "controllerConfig.timezone %r is not a timezone this controller can resolve; timers "
            "read cron in UTC instead",
            name,
        )
        return ZoneInfo("UTC")


def next_occurrence(timer: StoredTimer, zone: ZoneInfo) -> datetime | None:
    """The timer's next occurrence, in UTC: the first after ``last_scheduled_for``, else after
    ``created_at``. A one-off's is its ``at`` and, once that is consumed, its pending retry: none
    when no retry is pending. A cron timer has none when no match within :data:`SEARCH_HORIZON` has
    an instant."""
    if timer.cron is None:
        return timer.at if timer.last_scheduled_for is None else timer.retry_at
    base = timer.last_scheduled_for or timer.created_at
    wildcard = _follows_wall_clock(timer.cron)
    # A match in a repeated interval can precede the base's reading in wall time and still have
    # its second pass after the base.
    start = _reading(base, zone)
    matches = croniter(timer.cron, start - _repeat_length(start, zone))
    best: datetime | None = None
    while True:
        match = matches.get_next(datetime)
        if best is None and match - start > SEARCH_HORIZON:
            return None
        instants = _instants(match, zone, wildcard=wildcard)
        # Every later match's instants are at or after this one's first.
        if best is not None and instants and instants[0] >= best:
            return best
        for instant in instants:
            if instant > base and (best is None or instant < best):
                best = instant


def due_occurrence(timer: StoredTimer, zone: ZoneInfo, now: datetime) -> datetime | None:
    """The occurrence a pass at ``now`` consumes, else ``None`` when the timer is not due: the
    latest occurrence at or before ``now``, so after downtime at most one missed occurrence runs."""
    first = next_occurrence(timer, zone)
    if first is None or first > now:
        return None
    if timer.cron is None:
        return first
    wildcard = _follows_wall_clock(timer.cron)
    # A match in a repeated interval can follow the reading of `now` in wall time and still have
    # its first pass before `now`. croniter's get_prev answers the match strictly before its base:
    # a base one microsecond on includes a match falling exactly there.
    end = _reading(now, zone)
    matches = croniter(timer.cron, end + _repeat_length(end, zone) + timedelta(microseconds=1))
    best: datetime | None = None
    # `first` is an occurrence at or before `now`, so the walk reaches one.
    while True:
        instants = _instants(matches.get_prev(datetime), zone, wildcard=wildcard)
        # Every earlier match's instants are at or before this one's last.
        if best is not None and instants and instants[-1] <= best:
            return best
        for instant in instants:
            if instant <= now and (best is None or instant > best):
                best = instant


def _follows_wall_clock(cron: str) -> bool:
    """Vixie cron's split: a cron whose minute or hour field is a wildcard (``*``, ``*/N``) follows
    the wall clock across a DST change; any other runs at a fixed time."""
    minute, hour = cron.split()[:2]
    return minute.startswith("*") or hour.startswith("*")


def _instants(match: datetime, zone: ZoneInfo, *, wildcard: bool) -> tuple[datetime, ...]:
    """The UTC instants, ascending, of the naive wall-clock ``match`` (Vixie cron's DST rule): an
    ordinary reading has one; a reading the clock repeats has both passes for a wildcard cron and
    the first alone for a fixed-time one; a reading the clock skips has none for a wildcard cron
    and, for a fixed-time one, the first minute after the skipped interval."""
    first, second = _folds(match, zone)
    if first == second:
        return (first,)
    if first < second:
        return (first, second) if wildcard else (first,)
    if wildcard:
        return ()
    while first > second:
        match += timedelta(minutes=1)
        first, second = _folds(match, zone)
    return (first,)


def _folds(reading: datetime, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """The naive ``reading`` in UTC under ``fold=0`` and ``fold=1`` (PEP 495): equal on an ordinary
    reading, ascending on a repeated one (its two passes), descending on a skipped one."""
    return (
        reading.replace(tzinfo=zone, fold=0).astimezone(UTC),
        reading.replace(tzinfo=zone, fold=1).astimezone(UTC),
    )


def _reading(instant: datetime, zone: ZoneInfo) -> datetime:
    """``instant`` as ``zone``'s wall clock reads it, naive."""
    return instant.astimezone(zone).replace(tzinfo=None, fold=0)


def _repeat_length(reading: datetime, zone: ZoneInfo) -> timedelta:
    """How long ``zone``'s clock repeats the naive ``reading``; zero for one it reads once."""
    first, second = _folds(reading, zone)
    return max(second - first, timedelta(0))


def in_error(timer: StoredTimer) -> bool:
    """Whether ``timer`` is a one-off whose retries are used up."""
    return timer.failed_runs == MAX_FAILED_RUNS


def project_slug(repo: str) -> str:
    """The project key a timer's ``repo`` and an environment's env-id share."""
    return naming.slugify(repo)


class TimerService:
    def __init__(
        self,
        store: TimerStore,
        metadata_store: MetadataStore,
        stream: FleetStreamHub,
        *,
        timezone: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._meta = metadata_store
        self._zone = resolve_timezone(timezone)
        self._clock = clock
        self._stream = stream
        store.observe(self._publish)

    @property
    def zone(self) -> ZoneInfo:
        return self._zone

    # --- the fleet family ----------------------------------------------------------------

    def list(self, repo: str | None = None) -> list[Timer]:
        """Every timer, in creation order; with ``repo``, those of that repository's project."""
        timers = self._store.list()
        if repo is not None:
            slug = project_slug(repo)
            timers = tuple(t for t in timers if project_slug(t.repo) == slug)
        return [self.project(t) for t in timers]

    def get(self, timer_id: str) -> Timer:
        timer = self._store.get(timer_id)
        if timer is None:
            raise _timer_not_found(timer_id)
        return self.project(timer)

    def create(self, repo: str, spec: CreateEnvironmentTimerRequest) -> Timer:
        """Validate ``spec`` for ``repo``'s project and persist it."""
        require_repo_format(repo)
        title = spec.title.strip()
        if not title:
            raise _invalid("timer title must not be empty")
        require_display_name(title, "timer title")
        require_prompt(spec.prompt, "timer prompt")
        if (spec.at is None) == (spec.cron is None):
            raise _invalid("a timer takes exactly one of `at` or `cron`")
        now = self._clock()
        timer = StoredTimer(
            timer_id=self._new_id(),
            repo=repo,
            title=title,
            prompt=spec.prompt,
            at=spec.at.astimezone(UTC) if spec.at is not None else None,
            cron=self._cron(spec.cron, now) if spec.cron is not None else None,
            model=default_when_empty(spec.model),
            reasoning_effort=default_when_empty(spec.reasoning_effort),
            created_at=now,
        )
        try:
            self._store.add(timer)
        except TimerStoreUnreadable as exc:
            raise _store_unreadable(exc) from exc
        logger.info("timer %s created for %s: %r", timer.timer_id, repo, title)
        return self.project(timer)

    def delete(self, timer_id: str) -> None:
        """Drop the timer and its logs; it runs no more. A run that has picked or started an
        environment is not touched; a scheduled run that has not ends at its next attempt
        (``prompt_run.py``)."""
        self._delete(timer_id, lambda _timer: True)

    def exists(self, timer_id: str) -> bool:
        """Whether the timer is in the store: an in-memory read, which never blocks."""
        return self._store.get(timer_id) is not None

    def log(self, timer_id: str, kind: TimerLogRecord | None = None) -> TimerLog:
        """The condensed log of the run behind the timer's ``kind`` record, else behind its later
        one. ``404`` for an unknown timer, and for one with no such record."""
        found = self._store.run_log(timer_id, kind)
        if found is None:
            if self._store.get(timer_id) is None:
                raise _timer_not_found(timer_id)
            what = "has never run" if kind is None else f"has no last {kind.value}"
            raise ProblemException(404, ProblemType.not_found, f"timer {timer_id!r} {what}")
        return TimerLog(
            record=found.kind,
            started_at=found.record.started_at,
            ended_at=found.record.ended_at,
            lines=found.lines,
        )

    # --- the env family: the environment's own project -----------------------------------

    def list_for_env(self, env_id: str) -> list[Timer]:
        slug = self._env_project(env_id)
        return [self.project(t) for t in self._store.list() if project_slug(t.repo) == slug]

    def create_for_env(self, env_id: str, spec: CreateEnvironmentTimerRequest) -> Timer:
        meta = self._meta.read(env_id)
        if meta is None:
            raise _env_not_found(env_id)
        return self.create(meta.repo, spec)

    def delete_for_env(self, env_id: str, timer_id: str) -> None:
        """Drop one of the environment's project's timers. Another project's timer is not found
        here, exactly as a timer that does not exist."""
        slug = self._env_project(env_id)
        self._delete(timer_id, lambda timer: project_slug(timer.repo) == slug)

    # --- the scheduler's reads and writes ------------------------------------------------

    def in_flight(self) -> list[StoredTimer]:
        """Every timer whose ``running`` is set."""
        return [timer for timer in self._store.list() if timer.running is not None]

    def run_pass(self, now: datetime) -> list[StoredTimer]:
        """Consume every occurrence due at ``now``, and answer the timers whose run this pass
        started, each with ``running`` set.

        A timer whose run is still in flight has its occurrence consumed and nothing more: no
        second run and no record (the overlap rule). The moved ``lastScheduledFor`` still commits,
        and so publishes. A one-off's retry is the exception: one due while a run is in flight —
        a run now, the only run a pending retry can meet — stays pending."""
        started: list[StoredTimer] = []
        for timer in self._store.list():
            changed = self._store.update(timer.timer_id, partial(self._consume, now=now))
            if changed is None:
                continue
            before, after = changed
            if before.running is None and after.running is not None:
                started.append(after)
        return started

    def run_now(self, timer_id: str) -> StoredTimer:
        """Mark an extra run of the timer started, and answer the timer with ``running`` set. The
        schedule is left alone: ``lastScheduledFor`` and a pending retry do not move, and the run
        is scheduled for the moment it was asked for. ``404`` for an unknown timer, ``409`` while a
        run is in flight."""
        try:
            changed = self._store.update(timer_id, partial(_start_run, now=self._clock()))
        except TimerStoreUnreadable as exc:
            raise _store_unreadable(exc) from exc
        if changed is None:
            raise _timer_not_found(timer_id)
        before, after = changed
        if before.running is not None:
            raise ProblemException(
                409,
                ProblemType.conflict,
                f"timer {timer_id!r} has a run in flight",
                detail=f"the run scheduled for {before.running.scheduled_for.isoformat()}",
            )
        return after

    def retire(self, now: datetime) -> list[str]:
        """Delete every one-off whose occurrence is consumed and whose last run ended
        :data:`ONE_OFF_RETENTION` or more before ``now``, and answer their ids. A timer whose run
        is in flight is kept, and so is a one-off with a retry pending or in the error state."""
        retired: list[str] = []
        for timer in self._store.list():
            if self._store.delete(timer.timer_id, partial(_expired, now=now)):
                logger.info(
                    "timer %s: a one-off %d days past its last run is deleted",
                    timer.timer_id,
                    ONE_OFF_RETENTION.days,
                )
                retired.append(timer.timer_id)
        return retired

    def update_running(self, timer_id: str, **fields: Any) -> None:
        """Write ``fields`` into the timer's ``running`` record. A timer deleted mid-run stays
        deleted."""
        self._store.update(timer_id, partial(_with_running, fields=fields))

    def finish(
        self, timer_id: str, record: TimerSuccess | TimerFailure, log: list[str] | None
    ) -> None:
        """Record a run's outcome with its condensed log — ``None``: the run left none — and clear
        ``running``, in one write with what the outcome does to a one-off's retries
        (:func:`_end_run`). A timer deleted mid-run stays deleted, and the outcome and log are
        discarded."""
        success = isinstance(record, TimerSuccess)
        kind = TimerLogRecord.success if success else TimerLogRecord.failure
        self._store.record_run(timer_id, kind, partial(_end_run, record=record), log)

    def record_forced_stop(self, timer_id: str, record: TimerForcedStop) -> None:
        """Land ``record`` as the timer's ``lastForcedStop``. A deleted timer records nothing."""
        self._store.update(
            timer_id, lambda timer: timer.model_copy(update={"last_forced_stop": record})
        )

    def _consume(self, timer: StoredTimer, now: datetime) -> StoredTimer:
        occurrence = due_occurrence(timer, self._zone, now)
        if occurrence is None:
            return timer
        if timer.running is not None:
            if timer.retry_at is not None:
                return timer
            logger.info(
                "timer %s: the occurrence of %s is not scheduled — the run of %s is in flight",
                timer.timer_id,
                occurrence.isoformat(),
                timer.running.scheduled_for.isoformat(),
            )
            return timer.model_copy(update={"last_scheduled_for": occurrence})
        running = TimerRunning(scheduled_for=occurrence, started_at=now, started_environment=False)
        return timer.model_copy(
            update={
                "last_scheduled_for": occurrence,
                "running": running,
                "running_scheduled": True,
                "retry_at": None,
            }
        )

    # --- helpers -------------------------------------------------------------------------

    def project(self, timer: StoredTimer) -> Timer:
        """The wire ``Timer``: the stored record plus the zone in effect, ``nextRunAt`` and
        ``inError``."""
        return Timer(
            timer_id=timer.timer_id,
            repo=timer.repo,
            title=timer.title,
            prompt=timer.prompt,
            at=timer.at,
            cron=timer.cron,
            timezone=self._zone.key,
            model=timer.model,
            reasoning_effort=timer.reasoning_effort,
            created_at=timer.created_at,
            next_run_at=next_occurrence(timer, self._zone),
            last_scheduled_for=timer.last_scheduled_for,
            running=timer.running,
            last_success=timer.last_success,
            last_failure=timer.last_failure,
            last_forced_stop=timer.last_forced_stop,
            failed_runs=timer.failed_runs,
            retry_at=timer.retry_at,
            in_error=in_error(timer),
        )

    def _publish(self, timers: tuple[StoredTimer, ...]) -> None:
        self._stream.publish_timers([self.project(t) for t in timers])

    def _delete(self, timer_id: str, in_scope: Callable[[StoredTimer], bool]) -> None:
        try:
            deleted = self._store.delete(timer_id, in_scope)
        except TimerStoreUnreadable as exc:
            raise _store_unreadable(exc) from exc
        if not deleted:
            raise _timer_not_found(timer_id)
        logger.info("timer %s deleted", timer_id)

    def _env_project(self, env_id: str) -> str:
        """The project slug of an environment's record, else ``404``."""
        meta = self._meta.read(env_id)
        if meta is None:
            raise _env_not_found(env_id)
        return project_slug(meta.repo)

    def _cron(self, raw: str, now: datetime) -> str:
        try:
            return cron_expression(raw, now.astimezone(self._zone))
        except ValueError as exc:
            raise _invalid(str(exc)) from exc

    def _new_id(self) -> str:
        while True:
            timer_id = secrets.token_hex(TIMER_ID_BYTES)
            if self._store.get(timer_id) is None:
                return timer_id


def _start_run(timer: StoredTimer, now: datetime) -> StoredTimer:
    if timer.running is not None:
        return timer
    running = TimerRunning(scheduled_for=now, started_at=now, started_environment=False)
    return timer.model_copy(update={"running": running})


def _end_run(timer: StoredTimer, record: TimerSuccess | TimerFailure) -> StoredTimer:
    """``timer`` with its run ended in ``record`` and ``running`` cleared. A success ends a
    one-off's retries, the error state included. A failure of a one-off's scheduled run counts in
    ``failed_runs`` and sets the retry :data:`RETRY_DELAY` after the run ended, or none once
    :data:`MAX_FAILED_RUNS` have failed; a failed run now leaves both as they were."""
    update: dict[str, Any] = {"running": None, "running_scheduled": False}
    if isinstance(record, TimerSuccess):
        update |= {"last_success": record, "failed_runs": None, "retry_at": None}
    else:
        update["last_failure"] = record
        if timer.cron is None and timer.running_scheduled:
            failed = (timer.failed_runs or 0) + 1
            retry = failed < MAX_FAILED_RUNS
            update |= {
                "failed_runs": failed,
                "retry_at": record.ended_at + RETRY_DELAY if retry else None,
            }
    return timer.model_copy(update=update)


def _expired(timer: StoredTimer, now: datetime) -> bool:
    """Whether ``timer`` is a one-off past its retention: its occurrence consumed, no run in flight,
    no retry pending, not in the error state, and its last run — else the consumed occurrence —
    ended :data:`ONE_OFF_RETENTION` before ``now``."""
    if timer.cron is not None or timer.last_scheduled_for is None or timer.running is not None:
        return False
    if timer.retry_at is not None or in_error(timer):
        return False
    ends = [r.ended_at for r in (timer.last_success, timer.last_failure) if r is not None]
    return max([timer.last_scheduled_for, *ends]) + ONE_OFF_RETENTION <= now


def _with_running(timer: StoredTimer, fields: dict[str, Any]) -> StoredTimer:
    if timer.running is None:
        return timer
    return timer.model_copy(update={"running": timer.running.model_copy(update=fields)})


def require_prompt(prompt: str, subject: str) -> None:
    """Refuse ``422 validation-error`` unless ``prompt`` — what ``subject`` names in the refusal —
    is not blank and holds at most :data:`MAX_PROMPT_LENGTH` characters."""
    if not prompt.strip():
        raise _invalid(f"{subject} must not be empty")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise _invalid(f"{subject} must be at most {MAX_PROMPT_LENGTH} characters")


def default_when_empty(value: str | None) -> str | None:
    """An engine parameter, with an empty value meaning the engine's own default."""
    stripped = value.strip() if value is not None else ""
    return stripped or None


def _invalid(title: str) -> ProblemException:
    return ProblemException(422, ProblemType.validation_error, title)


def _timer_not_found(timer_id: str) -> ProblemException:
    return ProblemException(404, ProblemType.not_found, f"timer {timer_id!r} not found")


def _env_not_found(env_id: str) -> ProblemException:
    return ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")


def _store_unreadable(exc: TimerStoreUnreadable) -> ProblemException:
    # The set in memory is not the set on disk, so the write is refused rather than persisted over
    # timers still there.
    return ProblemException(
        409, ProblemType.conflict, "the timer store is unreadable", detail=str(exc)
    )
