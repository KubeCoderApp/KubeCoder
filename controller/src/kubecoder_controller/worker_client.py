"""WorkerClient — the controller's south-bound calls into the per-env worker (surface ③).

The worker serves a small control API on a dedicated port (``44555``) on the pod IP, in
cluster (D004); every request carries the per-env control token as a bearer. The controller
reaches it only for things that must happen *while the pod runs and return a result* — the
code-tunnel proxy and ``/status`` detail. It never polls the worker for env state; that comes
from the k8s watch (D002).

Transport failures (connect refused, timeout, DNS) map to :class:`WorkerUnreachable`, which
the API layer turns into ``502 worker-unreachable``.
"""

from __future__ import annotations

from urllib.parse import quote

import httpx

from kubecoder_contracts import (
    SessionListResponse,
    SessionOpResult,
    TunnelStatus,
    WorkerStatus,
)

CONTROL_PORT = 44555  # must match podcomposer.CONTROL_PORT (where the env pod binds it)


class WorkerUnreachable(Exception):
    """The worker could not be reached on its control port → surfaced as 502."""


class WorkerClient:
    def __init__(self, client: httpx.AsyncClient, control_port: int = CONTROL_PORT) -> None:
        self._client = client
        self._port = control_port

    def _base_url(self, pod_ip: str) -> str:
        return f"http://{pod_ip}:{self._port}"

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def _request(self, method: str, pod_ip: str, path: str, token: str) -> httpx.Response:
        try:
            resp = await self._client.request(
                method, f"{self._base_url(pod_ip)}{path}", headers=self._headers(token)
            )
        except httpx.HTTPError as exc:  # connect/timeout/protocol — the worker isn't answering
            raise WorkerUnreachable(str(exc)) from exc
        resp.raise_for_status()
        return resp

    async def get_tunnel(self, pod_ip: str, token: str) -> TunnelStatus:
        resp = await self._request("GET", pod_ip, "/capabilities/code-tunnel", token)
        return TunnelStatus.model_validate(resp.json())

    async def start_tunnel(self, pod_ip: str, token: str) -> TunnelStatus:
        resp = await self._request("POST", pod_ip, "/capabilities/code-tunnel/start", token)
        return TunnelStatus.model_validate(resp.json())

    async def stop_tunnel(self, pod_ip: str, token: str) -> None:
        await self._request("POST", pod_ip, "/capabilities/code-tunnel/stop", token)

    async def get_status(self, pod_ip: str, token: str) -> WorkerStatus:
        resp = await self._request("GET", pod_ip, "/status", token)
        return WorkerStatus.model_validate(resp.json())

    async def list_sessions(self, pod_ip: str, token: str) -> SessionListResponse:
        resp = await self._request("GET", pod_ip, "/sessions", token)
        return SessionListResponse.model_validate(resp.json())

    async def start_session(self, pod_ip: str, token: str) -> SessionOpResult:
        resp = await self._request("POST", pod_ip, "/sessions", token)
        return SessionOpResult.model_validate(resp.json())

    async def stop_session(self, pod_ip: str, token: str, name: str) -> None:
        await self._request("DELETE", pod_ip, f"/sessions/{quote(name, safe='')}", token)

    async def clear_session(self, pod_ip: str, token: str, name: str) -> SessionOpResult:
        resp = await self._request(
            "POST", pod_ip, f"/sessions/{quote(name, safe='')}/clear", token
        )
        return SessionOpResult.model_validate(resp.json())
