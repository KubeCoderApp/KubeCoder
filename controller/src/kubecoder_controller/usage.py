"""The Claude subscription's usage (slice 251): a fixed poll of the OAuth usage endpoint, with the
latest reading held in memory for ``GET /usage``.

The access token is the shared home's credential file's, read afresh on every poll. The controller
never writes that file and never refreshes the token: the refresh token is single-use and rotating,
and every ``claude`` in the fleet refreshes the same token family (D061,
``docs/operations/live-verification.md``). Nothing read from the file reaches a log line, an error
text or an answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from kubecoder_contracts import UsageReading, UsageStaleReason, UsageWindow, UsageWindowName

logger = logging.getLogger(__name__)

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
# The header set the verified live calls sent, the only one known to work: whether the endpoint
# needs the Claude Code user agent was never tested.
USAGE_HEADERS = {
    "anthropic-beta": "oauth-2025-04-20",
    "User-Agent": "claude-code/2.1.310",
    "Accept": "application/json",
}
USAGE_TIMEOUT_SECONDS = 15.0
POLL_INTERVAL_SECONDS = 600.0
MAX_BACKOFF_SECONDS = 3600.0
# Under the shared home, as the controller's own mount sees it (``StorageConfig.home_mount_path``).
CREDENTIALS_PATH = Path(".claude") / ".credentials.json"

NO_READING_YET = UsageReading(
    taken_at=None,
    stale=True,
    stale_reason=UsageStaleReason.no_reading_yet,
    windows=[],
    answer=None,
)

# Half of a UTF-16 pair without its other half: JSON can escape one, UTF-8 has no form for it.
_UNPAIRED_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AccessToken:
    value: str = field(repr=False)
    expires_at: datetime


def read_access_token(path: Path) -> AccessToken | None:
    """The credential file's access token and its expiry, and nothing else of the file. ``None``
    when the file is missing or unreadable, or holds no access token with an ``expiresAt``."""
    try:
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    oauth = raw.get("claudeAiOauth") if isinstance(raw, dict) else None
    if not isinstance(oauth, dict):
        return None
    value = oauth.get("accessToken")
    expires_ms = oauth.get("expiresAt")
    if not isinstance(value, str) or not value:
        return None
    if isinstance(expires_ms, bool) or not isinstance(expires_ms, int | float):
        return None
    try:
        expires_at = datetime.fromtimestamp(expires_ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return AccessToken(value, expires_at)


def parse_windows(body: Any) -> list[UsageWindow]:
    """The reading's windows out of the endpoint's ``200`` body, ``five_hour`` then ``seven_day``;
    a window answered ``null``, or with a ``null`` ``resets_at``, is left out. Raises
    ``ValueError`` naming the first field it cannot read and the value it holds."""
    if not isinstance(body, dict):
        raise ValueError("the body is not an object")
    windows: list[UsageWindow] = []
    for name in UsageWindowName:
        if name.value not in body:
            raise ValueError(f"no {name.value}")
        entry = body[name.value]
        if entry is None:
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"{name.value} is not an object: {entry!r}")
        utilization = entry.get("utilization")
        if isinstance(utilization, bool) or not isinstance(utilization, int | float):
            raise ValueError(f"{name.value}.utilization: {utilization!r}")
        resets = entry.get("resets_at")
        if resets is None:
            continue
        if not isinstance(resets, str):
            raise ValueError(f"{name.value}.resets_at: {resets!r}")
        try:
            resets_at = datetime.fromisoformat(resets)
        except ValueError:
            raise ValueError(f"{name.value}.resets_at: {resets!r}") from None
        if resets_at.tzinfo is None:
            raise ValueError(f"{name.value}.resets_at: {resets!r}")
        try:
            resets_at = resets_at.astimezone(UTC)
        except OverflowError:
            raise ValueError(f"{name.value}.resets_at: {resets!r}") from None
        try:
            share = utilization / 100
        except OverflowError:
            raise ValueError(f"{name.value}.utilization: {utilization!r}") from None
        # The endpoint's sub-second part differs between its fields, so it is noise.
        windows.append(
            UsageWindow(window=name, share=share, resets_at=resets_at.replace(microsecond=0))
        )
    return windows


def sendable(answer: dict[str, Any]) -> dict[str, Any]:
    """``answer`` as a reading can carry it: as it came, with U+FFFD in place of each unpaired
    surrogate in a key or a value. Raises when a reading holding it still does not serialise, as
    with one nested too deep, since every frame and every ``GET /usage`` would then raise too."""
    text = json.dumps(answer, ensure_ascii=False)
    sent = json.loads(_UNPAIRED_SURROGATE.sub("\N{REPLACEMENT CHARACTER}", text))
    NO_READING_YET.model_copy(update={"answer": sent}).model_dump_json(by_alias=True)
    return sent


def retry_after_seconds(response: httpx.Response, now: datetime) -> float | None:
    """The response's ``Retry-After`` as seconds from ``now`` — delta-seconds or an HTTP date;
    ``None`` when it carries none this can read."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max((at - now).total_seconds(), 0.0)


class UsagePoller:
    """Polls the usage endpoint every 10 minutes from :meth:`start`, the first poll at once, holds
    the latest :class:`UsageReading`, and hands every poll's reading to ``publish`` (the fleet
    stream's ``usage`` channel) the moment it is held.

    The reading carries the endpoint's last :func:`sendable` answer whole, beside the windows read
    off it: a ``200`` whose windows cannot be read still brings its answer, and any other outcome
    leaves the answer held before it.

    A failed call keeps the last windows, marks the reading stale and backs off: the interval
    doubles from 10 minutes up to an hour, and a ``Retry-After`` asking for longer is waited out;
    the first readable answer brings it back to 10 minutes. A poll that makes no call — no
    credential, or a token past its ``expiresAt`` — is no failure and keeps the 10-minute cadence.
    """

    def __init__(
        self,
        credentials_path: Path,
        http_client: httpx.AsyncClient,
        *,
        publish: Callable[[UsageReading], None],
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._credentials_path = credentials_path
        self._http = http_client
        self._publish = publish
        self._clock = clock
        self._sleep = sleep
        self._reading = NO_READING_YET
        self._answer: dict[str, Any] | None = None
        self._backoff = POLL_INTERVAL_SECONDS
        self._task: asyncio.Task[None] | None = None

    @property
    def reading(self) -> UsageReading:
        return self._reading

    def start(self) -> None:
        if self._task is not None:
            return
        logger.info("usage poll starting (interval=%.0fs)", POLL_INTERVAL_SECONDS)
        self._task = asyncio.create_task(self._loop(), name="usage")

    async def stop(self) -> None:
        if self._task is None:
            return
        logger.info("usage poll stopping")
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                delay = await self.poll_once()
            except Exception:  # noqa: BLE001 — a poll failure must never kill the loop
                logger.exception("usage poll raised")
                delay = POLL_INTERVAL_SECONDS
            await self._sleep(delay)

    async def poll_once(self) -> float:
        """One poll; the seconds until the next."""
        token = await asyncio.to_thread(read_access_token, self._credentials_path)
        if token is None:
            return self._settle(self._stale(UsageStaleReason.no_credential), POLL_INTERVAL_SECONDS)
        if self._clock() >= token.expires_at:
            return self._settle(self._stale(UsageStaleReason.token_expired), POLL_INTERVAL_SECONDS)
        headers = {**USAGE_HEADERS, "Authorization": f"Bearer {token.value}"}
        try:
            response = await self._http.get(USAGE_URL, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("usage endpoint unreachable: %s", type(exc).__name__)
            return self._failed(UsageStaleReason.endpoint_error, None)
        taken_at = self._clock().replace(microsecond=0)
        status = response.status_code
        if status != 200:
            logger.warning("usage endpoint answered %d", status)
            if status in (401, 403):
                return self._failed(UsageStaleReason.token_rejected, response)
            if status == 429:
                return self._failed(UsageStaleReason.rate_limited, response)
            return self._failed(UsageStaleReason.endpoint_error, response)
        try:
            body = response.json()
            self._hold_answer(body)
            windows = parse_windows(body)
        except (ValueError, RecursionError) as exc:
            logger.warning("usage endpoint answered a body this cannot read: %s", exc)
            return self._failed(UsageStaleReason.endpoint_error, response)
        self._backoff = POLL_INTERVAL_SECONDS
        reading = UsageReading(
            taken_at=taken_at,
            stale=False,
            stale_reason=None,
            windows=windows,
            answer=self._answer,
        )
        return self._settle(reading, POLL_INTERVAL_SECONDS)

    def _hold_answer(self, body: Any) -> None:
        if not isinstance(body, dict):
            return
        try:
            self._answer = sendable(body)
        except Exception as exc:  # noqa: BLE001 — held, it would raise in every subscriber's stream
            logger.warning(
                "usage endpoint answered a body this cannot send on: %s", type(exc).__name__
            )

    def _stale(self, reason: UsageStaleReason) -> UsageReading:
        return UsageReading(
            taken_at=self._reading.taken_at,
            stale=True,
            stale_reason=reason,
            windows=self._reading.windows,
            answer=self._answer,
        )

    def _failed(self, reason: UsageStaleReason, response: httpx.Response | None) -> float:
        self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
        delay = self._backoff
        if response is not None:
            asked = retry_after_seconds(response, self._clock())
            if asked is not None:
                delay = max(delay, asked)
        return self._settle(self._stale(reason), delay)

    def _settle(self, reading: UsageReading, delay: float) -> float:
        before = self._reading
        self._reading = reading
        if before.stale_reason != reading.stale_reason:
            if reading.stale_reason is None:
                logger.info("usage reading fresh")
            else:
                logger.warning("usage reading stale: %s", reading.stale_reason.value)
        # Held first, then published, with no await between: the fleet stream seeds a connecting
        # subscriber from :attr:`reading`, so one seeded with the reading before this one is already
        # registered for this publish, and none is handed this one twice.
        self._publish(reading)
        return delay
