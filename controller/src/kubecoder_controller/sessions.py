"""SessionService — the per-env Claude-session proxy (slice 003 + 075, controller-api.md).

``GET/POST/DELETE /environments/{id}/sessions`` forward to the worker's surface-③ session ops on
the pod IP + control port, exactly mirroring the code-tunnel proxy. The env must be ``running``
(else ``409``); the worker being unreachable is ``502 worker-unreachable``. The control token is
read back from the per-env Secret (the controller generated it at bring-up but keeps no copy — no
DB, D019).

Slice 075 extends the proxy with the **headless drive** ops — create / send / response-stream /
log / interrupt / unified status — still a **stateless** proxy (no per-session state; the pod IP
+ control token are re-resolved per call). Headless-only ops live under ``.../sessions/headless/…``;
status/end/list stay unified. ``send`` is a **202 passthrough** (no body); ``response`` **STREAMS**
the worker SSE straight through — surface ①'s one *passthrough* stream (see
:func:`open_response_stream` + :meth:`SessionService.response`).

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off
the event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.

Unlike the tunnel proxy, the worker's session ops carry a richer error surface. The worker's
own HTTP responses pass through, reconstructed as the controller's own problem+json: a worker
``404`` (unknown session) → ``404 not-found``; a worker **``409`` (headless send to a busy
session) → ``409 session-busy``** — kept distinct from the controller's own env-not-running
``409 conflict`` by its problem ``type`` (M3); a worker ``500`` → ``500 internal``. The headless
create alone relays its refusals instead, with the worker's type and title (``_CREATE_REFUSALS``).
Transport failures stay ``502 worker-unreachable``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager
from types import MappingProxyType
from typing import Literal, TypeVar
from urllib.parse import quote

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    EnvStatus,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    Problem,
    ProblemType,
    SessionCwdsResponse,
    SessionListResponse,
    SessionLogResponse,
    SessionOpResult,
    SessionStartRequest,
    StatusSnapshot,
)

from .auth import read_control_token
from .errors import (
    ENV_NOT_READY_DETAIL,
    ENV_NOT_READY_TITLE,
    ENV_REQUEST_FAILED_DETAIL,
    ENV_UNREACHABLE_DETAIL,
    ENV_UNREACHABLE_TITLE,
    ProblemException,
)
from .k8s import K8sClient
from .live import LiveCache
from .store import EnvironmentStore
from .worker_client import CONTROL_PORT, WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)

T = TypeVar("T")

# The response stream's ``format`` vocabulary, the worker's (worker-api.md § Response stream (SSE)).
ResponseFormat = Literal["condensed", "raw"]

# A worker status ① relays rather than maps → the ① status and type it answers with.
Refusals = Mapping[int, tuple[int, ProblemType]]
_NO_REFUSALS: Refusals = MappingProxyType({})

# The headless create's refusals (worker-api.md § Create a headless session): its `KUBECODER_` env
# NAME and its sandbox scope refusals are the worker's 400 validation-error, which ① answers as 422,
# its one malformed-request code; a sandboxed create on a pod composed without the profile is the
# worker's 409 capability-unavailable. The worker titles each with its cause.
_CREATE_REFUSALS: Refusals = MappingProxyType(
    {
        400: (422, ProblemType.validation_error),
        409: (409, ProblemType.capability_unavailable),
    }
)

# A response-stream source: given (pod_ip, token, name, wait_ms, offset, response_format), an
# async context manager that opens the worker's headless response SSE and yields the (body-unread)
# upstream httpx ``Response``. Mirrors ``notifications.open_worker_stream`` — the one streaming leg
# the buffered ``WorkerClient`` does not cover — so the passthrough rides a dedicated streaming
# client.
ResponseStreamSource = Callable[
    [str, str, str, "int | None", "int | None", "ResponseFormat | None"],
    AbstractAsyncContextManager[httpx.Response],
]


def open_response_stream(
    client: httpx.AsyncClient, control_port: int = CONTROL_PORT
) -> ResponseStreamSource:
    """Build the production response-stream source: a streaming httpx GET of the worker's
    ``/sessions/headless/{name}/response`` SSE on the pod IP + control port, returning the
    upstream response with its body unread (the caller checks status first, then yields the raw
    bytes straight through). ``client`` is the DEDICATED streaming client whose read timeout
    exceeds the worker heartbeat interval — NOT the shared 15 s worker client, which would kill a
    quiet-but-alive stream between heartbeats (CT-30)."""

    def factory(
        pod_ip: str,
        token: str,
        name: str,
        wait_ms: int | None,
        offset: int | None,
        response_format: ResponseFormat | None,
    ) -> AbstractAsyncContextManager[httpx.Response]:
        params: dict[str, object] = {}
        if wait_ms is not None:
            params["waitMs"] = wait_ms
        if offset is not None:
            params["offset"] = offset
        if response_format is not None:
            params["format"] = response_format
        return client.stream(
            "GET",
            f"http://{pod_ip}:{control_port}/sessions/headless/{quote(name, safe='')}/response",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "text/event-stream",
            },
            params=params or None,
        )

    return factory


class SessionService:
    def __init__(
        self,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        worker_client: WorkerClient,
        response_stream: ResponseStreamSource,
    ) -> None:
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._worker = worker_client
        self._response_stream = response_stream

    async def list(self, env_id: str) -> SessionListResponse:
        return await self._proxy(env_id, self._worker.list_sessions)

    async def list_cwds(self, env_id: str) -> SessionCwdsResponse:
        return await self._proxy(env_id, self._worker.list_cwds)

    async def start(
        self, env_id: str, request: SessionStartRequest | None = None
    ) -> SessionOpResult:
        return await self._proxy(
            env_id, lambda pod_ip, token: self._worker.start_session(pod_ip, token, request)
        )

    async def stop(self, env_id: str, name: str) -> None:
        await self._proxy(
            env_id, lambda pod_ip, token: self._worker.stop_session(pod_ip, token, name)
        )

    # --- headless drive (slice 075) — the buffered ops proxy through _proxy exactly like the
    # lifecycle ops; the response SSE (below) is the one streamed passthrough.

    async def create_headless(
        self, env_id: str, request: HeadlessCreateRequest | None
    ) -> StatusSnapshot:
        return await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.create_headless(pod_ip, token, request),
            _CREATE_REFUSALS,
        )

    async def send(self, env_id: str, name: str, request: HeadlessSendRequest) -> None:
        await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.send_headless(pod_ip, token, name, request),
        )

    async def get_log(
        self, env_id: str, name: str, head: int | None, tail: int | None
    ) -> SessionLogResponse:
        return await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.get_session_log(pod_ip, token, name, head, tail),
        )

    async def interrupt(self, env_id: str, name: str) -> None:
        await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.interrupt_headless(pod_ip, token, name),
        )

    async def status(self, env_id: str, name: str, wait_ms: int | None) -> StatusSnapshot:
        return await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.get_session_status(pod_ip, token, name, wait_ms),
        )

    async def response(
        self,
        env_id: str,
        name: str,
        wait_ms: int | None,
        offset: int | None,
        response_format: ResponseFormat | None,
    ) -> AsyncGenerator[bytes]:
        """The response-SSE passthrough (CT-30) — surface ①'s one *passthrough* stream, as
        against the server-originated env-state stream (``env_state_stream.py``).

        Resolve + open the worker stream + verify the upstream status BEFORE the first byte,
        then yield the worker's raw SSE frames straight through (a dumb passthrough — the
        controller neither parses nor re-frames ``event:``/``data:``, keeping the stateless-proxy
        property; the ① consumer parses them). A non-200 upstream is mapped exactly like the
        buffered endpoints (worker 404 → 404, 409 session-busy → 409, else 500) and raised with
        NO stream started, so it renders as problem+json; only a 200 begins yielding. The same
        pre-stream failures (env-not-running → 409, no pod IP / control token → 502, worker
        unreachable → 502) map identically because ``_resolve`` runs first. Closing the returned
        generator — the ① caller disconnects or the stream ends — exits the httpx stream context
        so the worker turn's reader unwinds; no leaked upstream stream."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        cm = self._response_stream(pod_ip, token, name, wait_ms, offset, response_format)
        try:
            upstream = await cm.__aenter__()
        except httpx.HTTPError as exc:  # connect/read timeout opening the stream — worker silent
            raise self._unreachable(env_id, exc) from exc
        if upstream.status_code != 200:
            # Drain the (small) problem body: it releases the connection AND it is the only error
            # text this leg has — no ``raise_for_status`` runs here, so there is no exception
            # message to log the way the buffered ops do.
            try:
                body = await upstream.aread()
            finally:
                await cm.__aexit__(None, None, None)
            raise self._worker_origin(env_id, upstream.status_code, body.decode("utf-8", "replace"))
        return self._passthrough(cm, upstream)

    # --- helpers -----------------------------------------------------------------------

    @staticmethod
    async def _passthrough(
        cm: AbstractAsyncContextManager[httpx.Response], upstream: httpx.Response
    ) -> AsyncGenerator[bytes]:
        """Yield the upstream SSE bytes verbatim, closing the httpx stream on exit (normal end
        OR the ① caller's disconnect, which closes this generator)."""
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await cm.__aexit__(None, None, None)

    async def _proxy(
        self,
        env_id: str,
        call: Callable[[str, str], Coroutine[object, object, T]],
        refusals: Refusals = _NO_REFUSALS,
    ) -> T:
        """Resolve the target, run the worker call off the result, and map both transport
        failures (→ 502) and worker-origin HTTP errors: a status in ``refusals`` is relayed with
        the worker's title, every other one goes through :meth:`_worker_origin`."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await call(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, exc) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in refusals:
                raise self._refusal(env_id, *refusals[status], exc.response) from exc
            raise self._worker_origin(env_id, status, str(exc)) from exc

    @staticmethod
    def _refusal(
        env_id: str, status: int, type_: ProblemType, response: httpx.Response
    ) -> ProblemException:
        """A worker refusal relayed to the ① caller: ``status`` and ``type_`` are this surface's
        for it, the title and detail the worker's own problem — the refusal's cause. An ordinary
        result, so it logs at ``debug``."""
        worker = Problem.model_validate_json(response.content)
        logger.debug(
            "worker session op refused env=%s status=%s: %s",
            env_id,
            response.status_code,
            worker.title,
        )
        return ProblemException(status, type_, worker.title, detail=worker.detail)

    def _resolve(self, env_id: str) -> tuple[str, str]:
        """(pod IP, control token) for a running env, or a mapped ProblemException.

        The two pre-flight guards refuse in the **same** words. Both fire on an env the store
        already calls ``running`` — not-running was refused two checks above — so neither is a
        cause the caller can act on differently, and which one fired is a diagnostic: it goes to
        the log."""
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        if env.status != EnvStatus.running:
            raise ProblemException(409, ProblemType.conflict, "environment is not running")
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            logger.debug("session op refused env=%s: no pod IP yet", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.debug("session op refused env=%s: no control token", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        return pod.pod_ip, token

    @staticmethod
    def _unreachable(env_id: str, exc: Exception) -> ProblemException:
        """502 with operator-facing copy only — the raw transport error goes to the log, tagged
        with the env. A transport error stringifies to "All connection attempts failed" and names
        neither the env nor the pod IP, so without ``env=`` the log line cannot be tied to the
        environment that failed."""
        logger.warning("worker session op unreachable env=%s: %s", env_id, exc)
        return ProblemException(
            502,
            ProblemType.worker_unreachable,
            ENV_UNREACHABLE_TITLE,
            detail=ENV_UNREACHABLE_DETAIL,
        )

    @staticmethod
    def _worker_origin(env_id: str, status: int, raw: str) -> ProblemException:
        """Map a worker-origin HTTP status to the controller's own problem+json — a worker 404 →
        404 not-found, a worker **409 → 409 session-busy** (the no-queue busy signal; only the
        headless send yields one — kept distinct from the controller's own env-not-running 409
        ``conflict`` by its ``session-busy`` type so an ① driver can tell "busy, re-poll" from an
        internal failure, M3), everything else (incl. 500) → 500 internal — and log the worker's
        raw error text, which the operator-facing problem deliberately never carries.

        Both worker-origin paths come through here: the buffered ops pass the ``httpx`` message,
        the response stream passes the worker's drained problem body.

        The level follows the outcome. A mapped 404/409 is an ordinary result whose curated title
        already tells the operator what happened, so its raw text logs at ``debug`` — routing an
        expected busy-session reply to ``warning`` would bury the real failures. The 500
        fall-through tells the operator only that the environment failed, never why, so its
        diagnostic goes to ``warning``, above the production INFO threshold."""
        if status == 404:
            problem = ProblemException(404, ProblemType.not_found, "session not found")
        elif status == 409:
            problem = ProblemException(
                409, ProblemType.session_busy, "session is busy with an in-flight turn"
            )
        else:
            problem = ProblemException(
                500,
                ProblemType.internal,
                "the session request failed inside the environment",
                detail=ENV_REQUEST_FAILED_DETAIL,
            )
        log = logger.warning if problem.problem.status == 500 else logger.debug
        log("worker session op failed env=%s status=%s: %s", env_id, status, raw)
        return problem
