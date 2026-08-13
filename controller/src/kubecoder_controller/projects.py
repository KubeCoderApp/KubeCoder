"""ProjectService — the per-env project-command proxy (slice 076, controller-api.md).

``GET /environments/{id}/projects`` and ``POST /environments/{id}/projects/{verb}`` forward to
the worker's surface-③ project routes on the pod IP + control port, exactly mirroring the
code-tunnel / session proxies. The controller stores **no** project state — it is stateless: the
pod IP + control token are re-resolved per call. The env must be ``running`` (else ``409``); the
worker being unreachable is ``502 worker-unreachable``. The control token is read back from the
per-env Secret (the controller generated it at bring-up but keeps no copy — no DB, D019).

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off the
event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.

Like the session proxy, the worker's project routes carry a richer error surface than the tunnel:
a worker ``404`` (unknown ``{verb}`` or a selector naming no component) → ``404 not-found``; a
worker ``500`` (malformed ``.kubecoder/project.yaml``) → ``500 internal``. There is no
session-busy concept here, so the plain 404/500 mapping suffices. A command that RUNS but FAILS is
a normal ``200`` result (``ok=false``, nonzero ``exitCode``) — the worker already carries it as a
200, so this proxy passes it straight through and never turns a failing build into an HTTP error.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import TypeVar

import anyio.to_thread
import httpx

from kubecoder_contracts import (
    EnvStatus,
    ProblemType,
    ProjectCommandResult,
    ProjectListResponse,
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
from .worker_client import WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ProjectService:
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

    async def list(self, env_id: str) -> ProjectListResponse:
        return await self._proxy(env_id, self._worker.list_projects)

    async def run(
        self, env_id: str, verb: str, project: str | None
    ) -> ProjectCommandResult:
        return await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.run_project_command(
                pod_ip, token, verb, project
            ),
        )

    # --- helpers -----------------------------------------------------------------------

    async def _proxy(
        self, env_id: str, call: Callable[[str, str], Coroutine[object, object, T]]
    ) -> T:
        """Resolve the target, run the worker call, and map both transport failures (→ 502) and
        worker-origin HTTP errors (404 → not-found, else 500 → internal)."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await call(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, exc) from exc
        except httpx.HTTPStatusError as exc:
            raise self._worker_origin(env_id, exc) from exc

    def _resolve(self, env_id: str) -> tuple[str, str]:
        """(pod IP, control token) for a running env, or a mapped ProblemException.

        The two pre-flight guards refuse in the **same** words. Both fire on an env the store
        already calls ``running`` — not-running was refused two checks above — so neither is a
        cause the caller can act on differently, and which one fired is a diagnostic: it goes to
        the log."""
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
            logger.debug("project op refused env=%s: no pod IP yet", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.debug("project op refused env=%s: no control token", env_id)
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
        logger.warning("worker project op unreachable env=%s: %s", env_id, exc)
        return ProblemException(
            502,
            ProblemType.worker_unreachable,
            ENV_UNREACHABLE_TITLE,
            detail=ENV_UNREACHABLE_DETAIL,
        )

    @staticmethod
    def _worker_origin(env_id: str, exc: httpx.HTTPStatusError) -> ProblemException:
        """Map a worker-origin HTTP status to the controller's own problem+json — a worker 404 →
        404 not-found (unknown ``{verb}`` or a selector naming no component), everything else
        (incl. a 500 from a malformed ``.kubecoder/project.yaml``) → 500 internal — and log the
        raw httpx error, which the operator-facing ``detail`` deliberately never carries.

        The level follows the outcome, as in the session proxy: the mapped 404 is an ordinary
        result whose curated title says what happened, so it logs at ``debug``; the 500
        fall-through tells the operator only that the environment failed, never why, so it logs at
        ``warning``."""
        status = exc.response.status_code
        if status == 404:
            problem = ProblemException(
                404, ProblemType.not_found, "unknown project verb or component"
            )
        else:
            problem = ProblemException(
                500,
                ProblemType.internal,
                "the project command failed inside the environment",
                detail=ENV_REQUEST_FAILED_DETAIL,
            )
        log = logger.warning if problem.problem.status == 500 else logger.debug
        log("worker project op failed env=%s status=%s: %s", env_id, status, exc)
        return problem
