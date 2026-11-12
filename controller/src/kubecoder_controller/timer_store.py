"""The durable store of timers — per-project scheduled prompts — on the ZFS share (slice 227).

One deployment-wide file beside the notification cursors and the minted client credentials, the
share's idiom for durable state too small for a database (D046/D061)::

    <zfs>/system/timers.json   # {"timers": [<StoredTimer>, ...]}, in creation order

Deployment-wide rather than under each project's ``<slug>/`` directory because a timer belongs to a
project that may have no environment at all, and the fleet-wide list is then one read.

**The file is read once, at construction**, and the process's copy is authoritative from then on:
the controller is a single replica, so every write goes through this instance. A write is a
whole-file read-modify-write under one lock, persisted tmp-then-replace, so a reader of the share
sees the old file or the new one, never a partial one.

**An absent file is no timers.** A file that is *there* and yields no timer list — it could not be
read or decoded, or holds no ``timers`` list — is logged as an error and reads as no timers, and
every write is refused with :class:`TimerStoreUnreadable` for the life of the process rather than
persisted over the timers still on disk. Startup is never refused over it. An entry that does not
read as a timer — a ``cron`` breaking the create rule (:func:`cron_expression`) included — is
dropped from the set with an error naming it; the next write leaves it out.

**One observer sees every change** (:meth:`TimerStore.observe`): it is handed the set as it stands,
then each set a write commits, all under the lock, so it sees them in commit order.

**Each timer keeps two run logs beside the file** — the condensed log of the run behind
``lastSuccess`` and of the one behind ``lastFailure`` (slice 237)::

    <zfs>/system/timer-logs/<timerId>-success.json   # {"startedAt", "endedAt", "lines": [...]}
    <zfs>/system/timer-logs/<timerId>-failure.json

A log is written in the write that lands its record (:meth:`TimerStore.record_run`), ahead of it,
and names its record's run by ``startedAt`` / ``endedAt``: a log that names another run — the two
files are not replaced as one — reads as none, so a record never reads the previous run's log. A
record landing with no log removes its kind's file; deleting a timer removes both.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from croniter import CroniterBadDateError, croniter
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from kubecoder_contracts import (
    TimerFailure,
    TimerForcedStop,
    TimerLogRecord,
    TimerRunning,
    TimerSuccess,
)

from .config import SYSTEM_SUBDIR

logger = logging.getLogger(__name__)

TIMERS_FILENAME = "timers.json"
TIMER_LOGS_DIRNAME = "timer-logs"

CRON_FIELDS = 5

# croniter's `R` (random) and `H` (hashed) field forms: `R` draws afresh on every expansion, so an
# occurrence computed from it is not a function of the stored expression.
_DRAWN_FIELD = re.compile(r"^[hr](\(|/|$)", re.IGNORECASE)

# What an unreadable file costs, said the same way in the log and on the wire.
UNREADABLE_TIMERS_CONSEQUENCE = (
    "no timer is listed or run, and no timer is created or deleted, until the file is readable "
    "and the controller has been restarted"
)


def cron_expression(raw: str, base: datetime) -> str:
    """``raw`` as a five-field croniter expression with an occurrence after ``base``, normalised to
    single spaces; a ``ValueError`` saying which rule it breaks otherwise."""
    fields = raw.split()
    if len(fields) != CRON_FIELDS:
        raise ValueError(
            "cron must be five fields — minute, hour, day of month, month, day of week — "
            "with no seconds field and no @ alias"
        )
    expression = " ".join(fields)
    if any(_DRAWN_FIELD.match(field) for field in fields):
        raise ValueError("cron fields must be explicit — no random (R) or hashed (H) values")
    if not croniter.is_valid(expression):
        raise ValueError(f"cron expression {expression!r} is not valid")
    try:
        croniter(expression, base).get_next(datetime)
    except CroniterBadDateError as exc:
        raise ValueError(f"cron expression {expression!r} never fires") from exc
    return expression


class StoredTimer(BaseModel):
    """A timer as the share holds it: the wire ``Timer`` less what a read computes (``nextRunAt``,
    ``inError``) or echoes from the deployment (``timezone``), plus ``runningScheduled``, which
    no read answers."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="ignore", frozen=True
    )

    timer_id: str
    repo: str
    title: str
    prompt: str
    at: datetime | None = None
    cron: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    created_at: datetime
    last_scheduled_for: datetime | None = None
    running: TimerRunning | None = None
    last_success: TimerSuccess | None = None
    last_failure: TimerFailure | None = None
    # Absent from a file written before slice 240; the next write of the timer adds it.
    last_forced_stop: TimerForcedStop | None = None
    # A one-off's retries (slice 255), absent from a file written before it. The three are fields
    # of the timer, never of a run record: `TimerRunning` and its siblings forbid an unknown field,
    # so a build without the field drops a timer that carries it there, and ignores it here.
    failed_runs: int | None = None
    retry_at: datetime | None = None
    # Whether `running` is the scheduler's own firing — a due occurrence or a retry — rather than
    # a run now.
    running_scheduled: bool = False

    @model_validator(mode="after")
    def _one_schedule(self) -> StoredTimer:
        if (self.at is None) == (self.cron is None):
            raise ValueError(f"timer {self.timer_id!r} carries not exactly one of `at` or `cron`")
        if self.cron is not None:
            cron_expression(self.cron, self.last_scheduled_for or self.created_at)
        return self


class _StoredLog(BaseModel):
    """A run's condensed log as the share holds it, naming its record's run."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)

    started_at: datetime
    ended_at: datetime
    lines: list[str]


@dataclass(frozen=True)
class RunLog:
    """One of a timer's records and the log of its run, read together."""

    kind: TimerLogRecord
    record: TimerSuccess | TimerFailure
    lines: list[str] | None  # None: the run left no log


def run_record(timer: StoredTimer, kind: TimerLogRecord) -> TimerSuccess | TimerFailure | None:
    return timer.last_success if kind is TimerLogRecord.success else timer.last_failure


def latest_record(timer: StoredTimer) -> TimerLogRecord | None:
    """The kind of the timer's later record, else ``None`` on a timer that has never run. A timer's
    runs never overlap, so the later start is the later run."""
    success, failure = timer.last_success, timer.last_failure
    if success is None and failure is None:
        return None
    if failure is None or (success is not None and success.started_at > failure.started_at):
        return TimerLogRecord.success
    return TimerLogRecord.failure


def _unobserved(_timers: tuple[StoredTimer, ...]) -> None:
    """The observer of a store nobody has called :meth:`TimerStore.observe` on."""


class TimerStoreUnreadable(RuntimeError):
    """The file was present at startup and no timer list could be read from it, so this process
    holds no set it may write over it."""


class TimerStore:
    """Every timer of the deployment, held in memory and persisted to the share on each write."""

    def __init__(self, zfs_root: Path) -> None:
        self._root = zfs_root
        # ONE file holding every timer, so one lock: each write is a read-modify-write over the
        # whole set, and two writers at once would otherwise lose one of the two updates.
        self._lock = threading.Lock()
        timers = self._read_share()
        self._unread = timers is None
        self._timers: tuple[StoredTimer, ...] = tuple(timers or ())
        self._observer: Callable[[tuple[StoredTimer, ...]], None] = _unobserved

    @property
    def path(self) -> Path:
        return self._root / SYSTEM_SUBDIR / TIMERS_FILENAME

    def observe(self, observer: Callable[[tuple[StoredTimer, ...]], None]) -> None:
        """Hand ``observer`` the set as it stands now, then every set a write commits, each call
        under the lock. It replaces any earlier observer, and must not block."""
        with self._lock:
            self._observer = observer
            observer(self._timers)

    def list(self) -> tuple[StoredTimer, ...]:
        """Every timer, in creation order."""
        return self._timers

    def get(self, timer_id: str) -> StoredTimer | None:
        return next((t for t in self._timers if t.timer_id == timer_id), None)

    def add(self, timer: StoredTimer) -> None:
        """Persist a new timer. Raises :class:`TimerStoreUnreadable` when the file was never
        read."""
        self._refuse_unread_write()
        with self._lock:
            self._commit((*self._timers, timer))

    def delete(self, timer_id: str, in_scope: Callable[[StoredTimer], bool]) -> bool:
        """Drop the timer under ``timer_id`` if ``in_scope`` admits it; ``False`` when there is no
        such timer in scope. Raises :class:`TimerStoreUnreadable` when the file was never read —
        ahead of the ``False``, which would be an answer about a set this process never saw."""
        self._refuse_unread_write()
        with self._lock:
            kept = tuple(t for t in self._timers if t.timer_id != timer_id or not in_scope(t))
            if len(kept) == len(self._timers):
                return False
            for kind in TimerLogRecord:
                self._log_path(timer_id, kind).unlink(missing_ok=True)
            self._commit(kept)
        return True

    def update(
        self, timer_id: str, change: Callable[[StoredTimer], StoredTimer]
    ) -> tuple[StoredTimer, StoredTimer] | None:
        """Replace the timer under ``timer_id`` with ``change`` of it, under the lock: ``(before,
        after)``, else ``None`` when there is no such timer, so a timer deleted meanwhile stays
        deleted. An ``after`` equal to ``before`` commits nothing. Raises
        :class:`TimerStoreUnreadable` when the file was never read, ahead of the ``None``."""
        self._refuse_unread_write()
        with self._lock:
            before = self.get(timer_id)
            if before is None:
                return None
            after = change(before)
            if after != before:
                self._commit(tuple(after if t.timer_id == timer_id else t for t in self._timers))
        return before, after

    def record_run(
        self,
        timer_id: str,
        kind: TimerLogRecord,
        change: Callable[[StoredTimer], StoredTimer],
        log: list[str] | None,
    ) -> bool:
        """Replace the timer under ``timer_id`` with ``change`` of it, which lands its ``kind``
        record, and that kind's log with ``log`` — ``None``: the run left none — under the lock.
        ``False`` when there is no such timer, and no log is written. Raises
        :class:`TimerStoreUnreadable` when the file was never read, ahead of the ``False``."""
        self._refuse_unread_write()
        with self._lock:
            before = self.get(timer_id)
            if before is None:
                return False
            after = change(before)
            record = run_record(after, kind)
            assert record is not None  # `change` lands the kind's record
            path = self._log_path(timer_id, kind)
            if log is None:
                path.unlink(missing_ok=True)
            else:
                stored = _StoredLog(
                    started_at=record.started_at, ended_at=record.ended_at, lines=log
                )
                _replace(path, stored.model_dump_json(by_alias=True))
            self._commit(tuple(after if t.timer_id == timer_id else t for t in self._timers))
        return True

    def run_log(self, timer_id: str, kind: TimerLogRecord | None) -> RunLog | None:
        """The timer's ``kind`` record — with ``None``, its later one — and that record's run's log,
        read together under the lock. ``None`` when there is no such timer or record."""
        with self._lock:
            timer = self.get(timer_id)
            if timer is None:
                return None
            if kind is None:
                kind = latest_record(timer)
            if kind is None:
                return None
            record = run_record(timer, kind)
            if record is None:
                return None
            path = self._log_path(timer_id, kind)
            if not path.is_file():
                return RunLog(kind, record, None)
            stored = _StoredLog.model_validate_json(path.read_bytes())
        ran = (stored.started_at, stored.ended_at) == (record.started_at, record.ended_at)
        return RunLog(kind, record, stored.lines if ran else None)

    def _log_path(self, timer_id: str, kind: TimerLogRecord) -> Path:
        return self._root / SYSTEM_SUBDIR / TIMER_LOGS_DIRNAME / f"{timer_id}-{kind.value}.json"

    def _refuse_unread_write(self) -> None:
        if self._unread:
            raise TimerStoreUnreadable(
                f"{SYSTEM_SUBDIR}/{TIMERS_FILENAME} on the share is present and could not be "
                f"read, so the controller holds no timer set to write over it: "
                f"{UNREADABLE_TIMERS_CONSEQUENCE}"
            )

    def _commit(self, timers: tuple[StoredTimer, ...]) -> None:
        """Write ``timers`` to the share, make them the process's set and hand them to the observer
        — the one path every change takes. The caller holds the lock."""
        payload = {"timers": [t.model_dump(mode="json", by_alias=True) for t in timers]}
        _replace(self.path, json.dumps(payload, indent=2) + "\n")
        self._timers = timers
        self._observer(timers)

    def _read_share(self) -> list[StoredTimer] | None:
        """The stored timers, ``[]`` for an absent file, ``None`` for a present one that yielded no
        timer list."""
        path = self.path
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            logger.error(
                "%s is present and could not be read: %s",
                path,
                UNREADABLE_TIMERS_CONSEQUENCE,
                exc_info=True,
            )
            return None
        entries = data.get("timers") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            logger.error("%s holds no list of timers: %s", path, UNREADABLE_TIMERS_CONSEQUENCE)
            return None
        timers: list[StoredTimer] = []
        for index, entry in enumerate(entries):
            try:
                timer = StoredTimer.model_validate(entry)
            except ValidationError as exc:
                logger.error(
                    "%s: timer entry %d does not read and is dropped; the next timer write "
                    "leaves it out of the file: %s",
                    path,
                    index,
                    exc,
                )
                continue
            if any(t.timer_id == timer.timer_id for t in timers):
                logger.error(
                    "%s: timer entry %d repeats the id %s and is dropped",
                    path,
                    index,
                    timer.timer_id,
                )
                continue
            timers.append(timer)
        return timers


def _replace(path: Path, content: str) -> None:
    """Write ``path`` whole, tmp-then-replace, so a reader sees the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
