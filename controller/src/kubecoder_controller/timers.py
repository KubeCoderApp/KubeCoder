"""Timers — per-project scheduled prompts (slice 227): the surface-① management half.

A timer names its project by ``repo`` (``owner/Name``), and projects compare by
``slugify(repo)`` — the key an env-id is built from — so a case-different reference to the same
repository names the same project, and no environment needs to exist for a timer to be created.
The env-scoped route family names no repo: it resolves the project from the environment's own
record, and a timer of any other project is not found there.

``nextRunAt`` is computed on every read, never stored: the next occurrence after
``lastScheduledFor`` (the last occurrence consumed), else after ``createdAt``. ``cron`` is read in
the deployment's ``timezone``, resolved once at construction; a name that does not resolve falls
back to UTC with an error log rather than refusing startup, and every read echoes the zone in
effect.

Every change the store commits is pushed on the fleet stream's timer channel, each timer projected
as a read answers it: the service observes its store from construction on.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

from kubecoder_contracts import CreateEnvironmentTimerRequest, ProblemType, Timer

from . import naming
from .environment_service import require_repo_format
from .errors import ProblemException
from .fleet_stream import FleetStreamHub
from .metadata import MetadataStore
from .rename_service import require_display_name
from .timer_store import StoredTimer, TimerStore, TimerStoreUnreadable

logger = logging.getLogger(__name__)

# A prompt is sent as one headless turn; the cap only bounds what the share and every read carry.
MAX_PROMPT_LENGTH = 65_536

CRON_FIELDS = 5

TIMER_ID_BYTES = 4

# croniter's `R` (random) and `H` (hashed) field forms: `R` draws afresh on every expansion, so an
# occurrence computed from it is not a function of the stored expression.
_DRAWN_FIELD = re.compile(r"^[hr](\(|/|$)", re.IGNORECASE)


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
    ``created_at``. A one-off has one occurrence, its ``at``, and none once that is consumed."""
    if timer.cron is None:
        return timer.at if timer.last_scheduled_for is None else None
    base = timer.last_scheduled_for or timer.created_at
    return croniter(timer.cron, base.astimezone(zone)).get_next(datetime).astimezone(UTC)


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
        if not spec.prompt.strip():
            raise _invalid("timer prompt must not be empty")
        if len(spec.prompt) > MAX_PROMPT_LENGTH:
            raise _invalid(f"timer prompt must be at most {MAX_PROMPT_LENGTH} characters")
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
            model=_default_when_empty(spec.model),
            reasoning_effort=_default_when_empty(spec.reasoning_effort),
            created_at=now,
        )
        try:
            self._store.add(timer)
        except TimerStoreUnreadable as exc:
            raise _store_unreadable(exc) from exc
        logger.info("timer %s created for %s: %r", timer.timer_id, repo, title)
        return self.project(timer)

    def delete(self, timer_id: str) -> None:
        """Drop the timer; it runs no more. A run already in flight is not touched."""
        self._delete(timer_id, lambda _timer: True)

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

    # --- helpers -------------------------------------------------------------------------

    def project(self, timer: StoredTimer) -> Timer:
        """The wire ``Timer``: the stored record plus the zone in effect and ``nextRunAt``."""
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
        """``raw`` as a five-field croniter expression that fires, normalised to single spaces."""
        fields = raw.split()
        if len(fields) != CRON_FIELDS:
            raise _invalid(
                "cron must be five fields — minute, hour, day of month, month, day of week — "
                "with no seconds field and no @ alias"
            )
        expression = " ".join(fields)
        if any(_DRAWN_FIELD.match(field) for field in fields):
            raise _invalid("cron fields must be explicit — no random (R) or hashed (H) values")
        if not croniter.is_valid(expression):
            raise _invalid(f"cron expression {expression!r} is not valid")
        try:
            croniter(expression, now.astimezone(self._zone)).get_next(datetime)
        except CroniterBadDateError as exc:
            raise _invalid(f"cron expression {expression!r} never fires") from exc
        return expression

    def _new_id(self) -> str:
        while True:
            timer_id = secrets.token_hex(TIMER_ID_BYTES)
            if self._store.get(timer_id) is None:
                return timer_id


def _default_when_empty(value: str | None) -> str | None:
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
