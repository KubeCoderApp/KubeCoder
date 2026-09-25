"""The headless-response nudge (slice 234, D277): an interactive session is told, in its own Claude
session, when a headless session it drives has a response. It is the controller's one
cross-environment action — it reads one environment's worker and writes to another's.

A **note** — "tell session S in environment A when headless session T in environment B has a
response" — is stored in A's own record (:class:`~kubecoder_controller.metadata.PendingNudge`) and
followed by one task on the lifespan loop:

1. **The watch** reads T's response the way ① ``get_session_response`` does
   (:meth:`SessionService.response`) and fires on anything but "still running": the turn's
   ``result`` event, or any refusal of the read but ``worker-unreachable``, which is read again.
   So is a stream that ends short of a result — ending a session closes its open streams that way,
   and the next read answers ``not-found``.
2. **The nudge** names T, B and the result's turn; a refusal has no turn.
3. **Delivery** into S through A's worker (``POST /sessions/{S}/inbox``). Delivered, or refused as
   no session S (``not-found``) or a headless S (``conflict``), the note leaves A's record.
   Everything else is retried: A not running, S unavailable, A's worker unreachable, and a previous
   deployment's worker, which has no inbox route and answers a bare ``text/plain`` 404.

A note is taken for an in-fleet interactive caller (:meth:`NudgeService.caller`) of the headless
send and response routes: when its send is accepted, and when the response it asks for is not ready
(:meth:`NudgeService.response`), which then answers at once instead of waiting.

The boot re-arms every stored note (:meth:`NudgeService.start`). A stop that leaves A stopped drops
A's notes (:meth:`NudgeService.drop`, called by the stop, kill and delete routes and a timer's
guarded stop); the stop inside a restart or an upgrade roll does not, so those keep them.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from functools import partial

import anyio.to_thread
import httpx

from kubecoder_contracts import EnvStatus, Problem, ProblemType

from .auth import read_control_token
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache
from .metadata import MetadataStore, PendingNudge
from .notifications import Backoff
from .sessions import SessionService, read_result
from .store import EnvironmentStore
from .worker_client import WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)

_REFUSALS = (ProblemType.not_found, ProblemType.conflict)


def nudge_text(env_id: str, session: str, turn: int | None) -> str:
    response = "a response" if turn is None else f"a response (turn {turn})"
    return (
        f"Headless session {session} on environment {env_id} has {response}. "
        "Fetch it with get_session_response."
    )


@dataclass(frozen=True)
class Caller:
    """A caller of the headless send and response routes that is nudged instead of waiting: the
    interactive session ``session`` in environment ``env_id``, as its fleet MCP registration names
    it."""

    env_id: str
    session: str


class NudgeService:
    """Takes, follows, delivers and drops the pending notes. Runs on the lifespan loop only."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        sessions: SessionService,
        worker_client: WorkerClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._meta = metadata_store
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._sessions = sessions
        self._worker = worker_client
        self._sleep = sleep
        # (A's env id, note id) → the task following that note.
        self._watches: dict[tuple[str, str], asyncio.Task[None]] = {}

    async def start(self) -> None:
        """Re-arm every stored note. Runs once the live cache is warm: before it every environment
        reads not running, and each watch would fire on that."""
        for env_id, nudge in await anyio.to_thread.run_sync(self._stored):
            self._arm(env_id, nudge)

    async def take(
        self, env_id: str, session: str, headless_env_id: str, headless_session: str
    ) -> None:
        """Note that ``session`` in ``env_id`` is told when ``headless_session`` in
        ``headless_env_id`` has a response — unless such a note is already pending. Raises
        ``KeyError`` when ``env_id`` has no record."""
        nudge = PendingNudge(
            id=uuid.uuid4().hex,
            session=session,
            headless_env_id=headless_env_id,
            headless_session=headless_session,
        )
        if await anyio.to_thread.run_sync(self._meta.add_nudge, env_id, nudge):
            logger.info(
                "env %s: session %s is nudged when %s/%s has a response",
                env_id,
                session,
                headless_env_id,
                headless_session,
            )
            self._arm(env_id, nudge)

    async def caller(self, env_id: str, session: str) -> Caller | None:
        """The caller two self-asserted identity headers name, when it is nudged: both are set and
        ``env_id`` has a record. claude.ai sends neither and a headless turn an empty session name,
        so both keep the wait."""
        if not env_id or not session:
            return None
        if await anyio.to_thread.run_sync(self._meta.read, env_id) is None:
            return None
        return Caller(env_id, session)

    async def response(
        self, caller: Caller, env_id: str, name: str, offset: int | None
    ) -> bytes | None:
        """``name``'s response in ``env_id`` as it stands, read without waiting: the worker's frames
        through the turn's result, or ``None`` once a note for ``caller`` is held — the turn still
        running, or its worker unreachable. Any other refusal of the read is raised."""
        try:
            stream = await self._sessions.response(env_id, name, 0, offset)
        except ProblemException as exc:
            if exc.problem.type != ProblemType.worker_unreachable:
                raise
        else:
            frames: list[bytes] = []
            result, _ = await read_result(_recorded(stream, frames), offset)
            if result is not None:
                return b"".join(frames)
        await self.take(caller.env_id, caller.session, env_id, name)
        return None

    async def drop(self, env_id: str) -> None:
        """Drop every note whose nudge goes to ``env_id``: a stop that leaves it stopped, or its
        delete."""
        for key in [key for key in self._watches if key[0] == env_id]:
            self._watches.pop(key).cancel()
        dropped = await anyio.to_thread.run_sync(self._meta.clear_nudges, env_id)
        if dropped:
            logger.info("env %s: dropped %d pending nudge(s)", env_id, len(dropped))

    async def stop(self) -> None:
        """Cancel and join every watch (lifespan shutdown). The notes stay stored for the next
        boot."""
        tasks = list(self._watches.values())
        self._watches.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- internals ---------------------------------------------------------------------

    def _arm(self, env_id: str, nudge: PendingNudge) -> None:
        key = (env_id, nudge.id)
        task = asyncio.create_task(self._follow(env_id, nudge), name=f"nudge-{env_id}-{nudge.id}")
        self._watches[key] = task
        task.add_done_callback(partial(self._finished, key))

    def _finished(self, key: tuple[str, str], task: asyncio.Task[None]) -> None:
        self._watches.pop(key, None)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("env %s: pending nudge %s failed", key[0], key[1], exc_info=exc)

    async def _follow(self, env_id: str, nudge: PendingNudge) -> None:
        text = await self._watch(nudge)
        await self._deliver(env_id, nudge, text)
        await anyio.to_thread.run_sync(self._meta.remove_nudge, env_id, nudge.id)

    async def _watch(self, nudge: PendingNudge) -> str:
        """The nudge's text, once the watched session's response is anything but still running."""
        env_id, name = nudge.headless_env_id, nudge.headless_session
        backoff = Backoff()
        offset: int | None = None
        while True:
            try:
                stream = await self._sessions.response(env_id, name, None, offset)
            except ProblemException as exc:
                if exc.problem.type != ProblemType.worker_unreachable:
                    logger.info(
                        "%s/%s answered %s (%s); nudging",
                        env_id,
                        name,
                        exc.problem.type,
                        exc.problem.title,
                    )
                    return nudge_text(env_id, name, None)
            else:
                backoff.reset()
                result, offset = await read_result(stream, offset)
                if result is not None:
                    return nudge_text(env_id, name, result.turn)
            await self._sleep(backoff.next())

    async def _deliver(self, env_id: str, nudge: PendingNudge, text: str) -> None:
        """Deliver ``text`` into ``nudge.session``, retrying until it is delivered or refused."""
        backoff = Backoff()
        while True:
            target = await anyio.to_thread.run_sync(self._resolve, env_id)
            if target is not None:
                pod_ip, token = target
                try:
                    await self._worker.deliver_to_session(pod_ip, token, nudge.session, text)
                except WorkerUnreachable as exc:
                    logger.debug("env %s: nudge delivery unreachable (%s); retrying", env_id, exc)
                except httpx.HTTPStatusError as exc:
                    if _refused(exc.response):
                        logger.info(
                            "env %s: session %s refused the nudge (%s); dropping it",
                            env_id,
                            nudge.session,
                            exc.response.status_code,
                        )
                        return
                    logger.debug(
                        "env %s: nudge delivery answered %s; retrying",
                        env_id,
                        exc.response.status_code,
                    )
                else:
                    logger.info("env %s: nudged session %s: %s", env_id, nudge.session, text)
                    return
            await self._sleep(backoff.next())

    # --- blocking (always run off-thread; touches k8s/disk) ----------------------------

    def _stored(self) -> list[tuple[str, PendingNudge]]:
        stored: list[tuple[str, PendingNudge]] = []
        for env_id in self._meta.list_env_ids():
            meta = self._meta.read(env_id)
            if meta is not None:
                stored.extend((env_id, nudge) for nudge in meta.nudges)
        return stored

    def _resolve(self, env_id: str) -> tuple[str, str] | None:
        """(pod IP, control token) for a running env, or ``None`` while it cannot take a delivery.
        ``read_control_token`` is fail-closed, so an unreadable Secret is a retry too."""
        env = self._store.get(env_id)
        if env is None or env.status != EnvStatus.running:
            return None
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = read_control_token(self._k8s, env_id)
        if token is None:
            return None
        return pod.pod_ip, token


async def _recorded(stream: AsyncGenerator[bytes], frames: list[bytes]) -> AsyncGenerator[bytes]:
    """``stream`` passed through, each chunk also appended to ``frames``."""
    async with aclosing(stream):
        async for chunk in stream:
            frames.append(chunk)
            yield chunk


def _refused(response: httpx.Response) -> bool:
    """The worker's problem+json ``not-found`` (no such session) or ``conflict`` (a headless
    one)."""
    if not response.headers.get("content-type", "").startswith("application/problem+json"):
        return False
    return Problem.model_validate_json(response.content).type in _REFUSALS
