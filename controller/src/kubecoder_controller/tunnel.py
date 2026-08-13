"""TunnelService — the per-env code-tunnel proxy (R14, controller-api.md).

``POST/GET/DELETE /environments/{id}/tunnel`` forward to the worker's code-tunnel capability
(surface ③) on the pod IP + control port. The env must be ``running`` (else ``409``); the
worker being unreachable is ``502 worker-unreachable``. The control token is read back from the
per-env Secret (the controller generated it at bring-up but keeps no copy — no DB, D019).

Past the gate a worker-origin non-2xx becomes the controller's own problem+json rather than a raw
500: the worker's three tunnel routes answer with one error, ``409 capability-unavailable`` (the
env's manifest leaves the code-tunnel capability off), and it keeps that slug here; anything else
is ``500 internal``. The mapping is also what makes the unauthenticated ``…/tunnel/open`` collapse
total — that route catches ``ProblemException`` **specifically** (a genuine bug must still 500), so
an unmapped worker error escaped it as a raw 500 and told an anonymous caller the env exists
(D2 no-leak).

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off
the event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import TypeVar

import anyio.to_thread
import httpx

from kubecoder_contracts import EnvStatus, ProblemType, TunnelStatus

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


class TunnelService:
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

    async def start(self, env_id: str) -> TunnelStatus:
        return await self._proxy(env_id, "start", self._worker.start_tunnel)

    async def status(self, env_id: str) -> TunnelStatus:
        return await self._proxy(env_id, "status", self._worker.get_tunnel)

    async def stop(self, env_id: str) -> None:
        await self._proxy(env_id, "stop", self._worker.stop_tunnel)

    # --- helpers -----------------------------------------------------------------------

    async def _proxy(
        self,
        env_id: str,
        op: str,
        call: Callable[[str, str], Coroutine[object, object, T]],
    ) -> T:
        """Resolve the target, run the worker call, and map both transport failures (→ 502) and
        worker-origin HTTP errors (409 → capability-unavailable, else 500 → internal). ``op`` is
        the log tag the three ops are told apart by — see :meth:`_unreachable`."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await call(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, op, exc) from exc
        except httpx.HTTPStatusError as exc:
            raise self._worker_origin(env_id, op, exc) from exc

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
            logger.debug("tunnel op refused env=%s: no pod IP yet", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.debug("tunnel op refused env=%s: no control token", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        return pod.pod_ip, token

    @staticmethod
    def _unreachable(env_id: str, op: str, exc: Exception) -> ProblemException:
        """502 with operator-facing copy only — the raw transport error goes to the log, tagged
        with the env and the tunnel op. A transport error stringifies to "All connection attempts
        failed" and names neither, and all three tunnel ops funnel through here, so without these
        two tags the line identifies neither the environment nor what was attempted."""
        logger.warning("worker tunnel %s unreachable env=%s: %s", op, env_id, exc)
        return ProblemException(
            502,
            ProblemType.worker_unreachable,
            ENV_UNREACHABLE_TITLE,
            detail=ENV_UNREACHABLE_DETAIL,
        )

    @staticmethod
    def _worker_origin(env_id: str, op: str, exc: httpx.HTTPStatusError) -> ProblemException:
        """Map a worker-origin HTTP status to the controller's own problem+json — a worker **409 →
        409 capability-unavailable** (the only error the worker's three tunnel routes raise: the
        env's manifest does not enable the capability), everything else (incl. 500) → 500 internal
        — and log the raw httpx error, which the operator-facing problem deliberately never carries.

        The tunnel's **own** status map, not a share of the session/project ones: a worker 409 means
        a third thing here. The slug is what carries that — the gate's env-not-running refusal is a
        409 too, so only ``capability-unavailable`` vs ``conflict`` tells an ① driver "this env has
        no tunnel to start" from "start the env first".

        The level follows the outcome, as in the other two proxies: the mapped 409 is an ordinary
        result whose curated title says what happened, so it logs at ``debug``; the 500
        fall-through tells the operator only that the environment failed, never why, so it logs at
        ``warning``."""
        status = exc.response.status_code
        if status == 409:
            problem = ProblemException(
                409,
                ProblemType.capability_unavailable,
                "code-tunnel is not enabled for this environment",
            )
        else:
            problem = ProblemException(
                500,
                ProblemType.internal,
                "the code-tunnel request failed inside the environment",
                detail=ENV_REQUEST_FAILED_DETAIL,
            )
        log = logger.warning if problem.problem.status == 500 else logger.debug
        log("worker tunnel %s failed env=%s status=%s: %s", op, env_id, status, exc)
        return problem
