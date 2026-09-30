"""Webhook delivery (slice 237): a JSON body POSTed to a URL a caller gave, best effort — how a
standalone prompt run's outcome reaches its caller.

A delivery is one JSON ``POST`` to one URL, with no signature, secret or authorization header. A
``2xx`` answer ends it. Any other answer, a connection error or a timeout is a failed attempt: the
next one follows :data:`FIRST_DELAY` later, the delay doubling after each further failure up to
:data:`MAX_DELAY`, and no attempt starts more than :data:`DELIVERY_SPAN` after the first. When the
last one fails the delivery is dropped with a log line naming it and its last failure.

Each delivery is a task of its own, held in memory only: :meth:`WebhookSender.stop` cancels every
one still pending, and nothing sends it again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

import httpx
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# The operator's ruled delivery schedule (slice 237, R2), in seconds; fixed, not configuration.
FIRST_DELAY = 1.0
MAX_DELAY = 300.0
DELIVERY_SPAN = 3600.0

# One attempt's bound, well inside MAX_DELAY.
ATTEMPT_TIMEOUT = httpx.Timeout(10.0)


class WebhookSender:
    """Delivers bodies to webhook URLs, each delivery a task of its own."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._tasks: set[asyncio.Task[None]] = set()

    def deliver(self, label: str, url: str, body: BaseModel) -> None:
        """Start delivering ``body``, serialised camelCase, to ``url``; answers at once. ``label``
        names the delivery in log lines."""
        content = body.model_dump_json(by_alias=True).encode()
        task = asyncio.create_task(self._deliver(label, url, content), name=f"webhook {label}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """Cancel every delivery still pending."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def _deliver(self, label: str, url: str, content: bytes) -> None:
        first = self._monotonic()
        delay = FIRST_DELAY
        attempts = 0
        while True:
            attempts += 1
            failure = await self._attempt(url, content)
            if failure is None:
                logger.info("%s: webhook delivered on attempt %d", label, attempts)
                return
            if self._monotonic() + delay - first > DELIVERY_SPAN:
                logger.warning(
                    "%s: webhook delivery dropped after %d attempts; the last one failed: %s",
                    label,
                    attempts,
                    failure,
                )
                return
            logger.info(
                "%s: webhook attempt %d failed (%s); the next follows in %gs",
                label,
                attempts,
                failure,
                delay,
            )
            await self._sleep(delay)
            delay = min(delay * 2, MAX_DELAY)

    async def _attempt(self, url: str, content: bytes) -> str | None:
        """One attempt: ``None`` on a ``2xx``, else what went wrong."""
        try:
            response = await self._client.post(
                url,
                content=content,
                headers={"Content-Type": "application/json"},
                timeout=ATTEMPT_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        if response.is_success:
            return None
        return f"answered {response.status_code}"
