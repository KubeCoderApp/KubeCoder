"""TunnelService — the per-env code-tunnel proxy (R14, controller-api.md).

``POST/GET/DELETE /environments/{id}/tunnel`` forward to the worker's code-tunnel capability
(surface ③) on the pod IP + control port. The env must be ``running`` (else ``409``); the
worker being unreachable is ``502 worker-unreachable``. The control token is read back from the
per-env Secret (the controller generated it at bring-up but keeps no copy — no DB, D019).

Resolving the target (env status, pod IP, control token) touches disk + k8s, so it runs off
the event loop via ``anyio.to_thread``; the worker call itself is async ``httpx``.
"""

from __future__ import annotations

import logging

import anyio.to_thread

from kubecoder_contracts import EnvStatus, ProblemType, TunnelStatus

from .auth import read_control_token
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache
from .store import EnvironmentStore
from .worker_client import WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)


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
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await self._worker.start_tunnel(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, "start", exc) from exc

    async def status(self, env_id: str) -> TunnelStatus:
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await self._worker.get_tunnel(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, "status", exc) from exc

    async def stop(self, env_id: str) -> None:
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            await self._worker.stop_tunnel(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, "stop", exc) from exc

    # --- helpers -----------------------------------------------------------------------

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
        token = read_control_token(self._k8s, env_id)
        if token is None:
            raise ProblemException(
                502, ProblemType.worker_unreachable, "control token is unavailable"
            )
        return pod.pod_ip, token

    @staticmethod
    def _unreachable(env_id: str, op: str, exc: Exception) -> ProblemException:
        """502 with operator-facing copy only — the raw transport error goes to the log, tagged
        with the env and the tunnel op. A transport error stringifies to "All connection attempts
        failed" and names neither, and all three tunnel ops funnel through here, so without these
        two tags the line identifies neither the environment nor what was attempted."""
        logger.warning("worker tunnel %s unreachable env=%s: %s", op, env_id, exc)
        return ProblemException(502, ProblemType.worker_unreachable, "worker is unreachable")
