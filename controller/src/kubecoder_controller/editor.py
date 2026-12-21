"""EditorService — an environment's editor token, read from its worker on each call.

``GET /environments/{id}/editor/token`` forwards to the worker's ``GET /capabilities/editor/token``
(surface ③) on the pod IP + control port, under the shared gate of the worker-proxied families:
an unknown env is ``404``, one that is not ``running`` is ``409 conflict``, and a pod with no IP
yet, an unreadable control token or a worker that does not answer is ``502 worker-unreachable``.
Past the gate a worker ``409`` — an editor that holds no token, its start still ahead or its token
unwritable — is ``409 capability-unavailable``, and anything else is ``500 internal``.

The token is the key to the editor's gate, so the controller keeps no copy of it: every call reads
it afresh, and it rides the response body alone. Nothing here logs it — the worker-origin log line
carries the httpx error, whose text names the URL and the status and never the body.

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off the
event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.
"""

from __future__ import annotations

import logging

import anyio.to_thread
import httpx

from kubecoder_contracts import EditorToken, EnvStatus, ProblemType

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


class EditorService:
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

    async def token(self, env_id: str) -> EditorToken:
        pod_ip, control_token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await self._worker.get_editor_token(pod_ip, control_token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, exc) from exc
        except httpx.HTTPStatusError as exc:
            raise self._worker_origin(env_id, exc) from exc

    def _resolve(self, env_id: str) -> tuple[str, str]:
        """(pod IP, control token) for a running env, or a mapped ProblemException.

        The two pre-flight guards refuse in the **same** words, as the other proxies' do: both fire
        on an env the store already calls ``running``, so which one fired is a diagnostic and goes
        to the log."""
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        if env.status != EnvStatus.running:
            raise ProblemException(409, ProblemType.conflict, "environment is not running")
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            logger.debug("editor token refused env=%s: no pod IP yet", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.debug("editor token refused env=%s: no control token", env_id)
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
        with the env, since a transport error's own text names neither the env nor the call."""
        logger.warning("worker editor token unreachable env=%s: %s", env_id, exc)
        return ProblemException(
            502,
            ProblemType.worker_unreachable,
            ENV_UNREACHABLE_TITLE,
            detail=ENV_UNREACHABLE_DETAIL,
        )

    @staticmethod
    def _worker_origin(env_id: str, exc: httpx.HTTPStatusError) -> ProblemException:
        """Map a worker-origin HTTP status to the controller's own problem+json — a worker **409 →
        409 capability-unavailable** (the editor holds no token), everything else → 500 internal —
        and log the raw httpx error, which the operator-facing problem never carries.

        The slug is what tells this route's two ``409`` answers apart: ``conflict`` is the gate's
        "start the env first", ``capability-unavailable`` the editor's "no token to give yet". The
        mapped 409 is an ordinary result and logs at ``debug``; the 500 fall-through tells the
        operator only that the environment failed, so it logs at ``warning``."""
        status = exc.response.status_code
        if status == 409:
            problem = ProblemException(
                409,
                ProblemType.capability_unavailable,
                "the environment's editor holds no token yet",
            )
        else:
            problem = ProblemException(
                500,
                ProblemType.internal,
                "the editor token request failed inside the environment",
                detail=ENV_REQUEST_FAILED_DETAIL,
            )
        log = logger.warning if problem.problem.status == 500 else logger.debug
        log("worker editor token failed env=%s status=%s: %s", env_id, status, exc)
        return problem
