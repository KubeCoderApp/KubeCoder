"""SessionService — the per-env Claude-session proxy (slice 003, controller-api.md).

``GET/POST/DELETE /environments/{id}/sessions`` (and ``.../sessions/{name}/clear``) forward
to the worker's surface-③ session ops on the pod IP + control port, exactly mirroring the
code-tunnel proxy. The env must be ``running`` (else ``409``); the worker being unreachable is
``502 worker-unreachable``. The control token is read back from the per-env Secret (the
controller generated it at bring-up but keeps no copy — no DB, D019).

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off
the event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.

Unlike the tunnel proxy, the worker's session ops carry a richer error surface. The worker's
own HTTP responses pass through, reconstructed as the controller's own problem+json: a worker
``404`` (unknown session on clear) → ``404 not-found``; a worker ``500`` (launch / relaunch
didn't survive) → ``500 internal``. Transport failures stay ``502 worker-unreachable``.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Coroutine
from typing import TypeVar

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    EnvStatus,
    ProblemType,
    SessionCwdsResponse,
    SessionListResponse,
    SessionOpResult,
)

from . import naming
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache
from .store import EnvironmentStore
from .worker_client import WorkerClient, WorkerUnreachable

CONTROL_TOKEN_KEY = "controlToken"

T = TypeVar("T")


class SessionService:
    def __init__(
        self,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        worker_client: WorkerClient,
    ) -> None:
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._worker = worker_client

    async def list(self, env_id: str) -> SessionListResponse:
        return await self._proxy(env_id, self._worker.list_sessions)

    async def list_cwds(self, env_id: str) -> SessionCwdsResponse:
        return await self._proxy(env_id, self._worker.list_cwds)

    async def start(self, env_id: str, cwd: str | None = None) -> SessionOpResult:
        return await self._proxy(
            env_id, lambda pod_ip, token: self._worker.start_session(pod_ip, token, cwd)
        )

    async def stop(self, env_id: str, name: str) -> None:
        await self._proxy(
            env_id, lambda pod_ip, token: self._worker.stop_session(pod_ip, token, name)
        )

    async def clear(self, env_id: str, name: str) -> SessionOpResult:
        return await self._proxy(
            env_id, lambda pod_ip, token: self._worker.clear_session(pod_ip, token, name)
        )

    # --- helpers -----------------------------------------------------------------------

    async def _proxy(
        self, env_id: str, call: Callable[[str, str], Coroutine[object, object, T]]
    ) -> T:
        """Resolve the target, run the worker call off the result, and map both transport
        failures (→ 502) and worker-origin HTTP errors (404 → not-found, 500 → internal)."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await call(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(exc) from exc
        except httpx.HTTPStatusError as exc:
            raise self._worker_origin(exc) from exc

    def _resolve(self, env_id: str) -> tuple[str, str]:
        """(pod IP, control token) for a running env, or a mapped ProblemException."""
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )
        if env.status != EnvStatus.running:
            raise ProblemException(
                409, ProblemType.conflict, "environment is not running"
            )
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            raise ProblemException(
                502, ProblemType.worker_unreachable, "environment pod has no IP yet"
            )
        return pod.pod_ip, self._control_token(env_id)

    def _control_token(self, env_id: str) -> str:
        secret = self._k8s.get_secret(naming.control_secret_name(env_id))
        raw = (getattr(secret, "data", None) or {}).get(CONTROL_TOKEN_KEY) if secret else None
        if not raw:
            raise ProblemException(
                502, ProblemType.worker_unreachable, "control token is unavailable"
            )
        return base64.b64decode(raw).decode("utf-8")

    @staticmethod
    def _unreachable(exc: Exception) -> ProblemException:
        return ProblemException(
            502, ProblemType.worker_unreachable, "worker is unreachable", detail=str(exc)
        )

    @staticmethod
    def _worker_origin(exc: httpx.HTTPStatusError) -> ProblemException:
        status = exc.response.status_code
        if status == 404:
            return ProblemException(404, ProblemType.not_found, "session not found")
        return ProblemException(
            500, ProblemType.internal, "worker session op failed", detail=str(exc)
        )
