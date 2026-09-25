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
    HeadlessCreateRequest,
    ProjectCommandResult,
    ProjectListResponse,
    SessionCwdsResponse,
    SessionListResponse,
    SessionLogResponse,
    SessionOpResult,
    SessionStartRequest,
    SshdHostIdentity,
    StatusSnapshot,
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

    async def _request(
        self,
        method: str,
        pod_ip: str,
        path: str,
        token: str,
        json_body: dict | None = None,
        params: dict[str, object] | None = None,
    ) -> httpx.Response:
        # A JSON body is sent only when one is given; bodyless calls stay byte-for-byte today's
        # wire (no Content-Type, no payload) so the worker's no-body paths are untouched. Query
        # params ride only when present (the drive endpoints' waitMs/head/tail forwards).
        kwargs: dict[str, object] = {"headers": self._headers(token)}
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        try:
            resp = await self._client.request(method, f"{self._base_url(pod_ip)}{path}", **kwargs)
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

    async def list_cwds(self, pod_ip: str, token: str) -> SessionCwdsResponse:
        resp = await self._request("GET", pod_ip, "/sessions/cwds", token)
        return SessionCwdsResponse.model_validate(resp.json())

    async def start_session(
        self, pod_ip: str, token: str, request: SessionStartRequest | None = None
    ) -> SessionOpResult:
        # Pure passthrough (D091): the start body rides as its verbatim camelCase dump, so a field
        # the controller knows nothing about still reaches the worker; with no body the call carries
        # none, leaving cwd resolution to the worker's single rule.
        body = request.model_dump(by_alias=True, exclude_none=True) if request is not None else None
        resp = await self._request("POST", pod_ip, "/sessions", token, json_body=body)
        return SessionOpResult.model_validate(resp.json())

    async def stop_session(self, pod_ip: str, token: str, name: str) -> None:
        await self._request("DELETE", pod_ip, f"/sessions/{quote(name, safe='')}", token)

    async def deliver_to_session(self, pod_ip: str, token: str, name: str, message: str) -> None:
        # One message into an interactive session's Claude inbox (slice 234); the worker answers
        # 204. Every refusal raises through _request's raise_for_status for the caller to read.
        await self._request(
            "POST",
            pod_ip,
            f"/sessions/{quote(name, safe='')}/inbox",
            token,
            json_body={"message": message},
        )

    async def set_env_name(self, pod_ip: str, token: str, name: str) -> None:
        # The best-effort live display-name push (slice 052, A2b): rewrite the running pod's
        # runtime name file without a restart. ``name`` is the already-trimmed value; an empty
        # string is a clear. Bearer is the per-env CONTROL token (NOT the self-action token), and
        # the worker answers 204. Transport failure → WorkerUnreachable; the rename caller swallows
        # any failure (CT-07).
        await self._request("POST", pod_ip, "/env-name", token, json_body={"name": name})

    async def put_sshd_host_identity(
        self, pod_ip: str, token: str, identity: SshdHostIdentity
    ) -> None:
        # The controller-owned SSH host identity (slice 170, §4.2 step 3) — the WHOLE identity every
        # time, no partial update and no read-back, so a certificate that arrives after the key is
        # a second full push. Sent WITHOUT exclude_none so a bare key travels as the contract's
        # explicit ``certificate: null``.
        await self._request(
            "PUT",
            pod_ip,
            "/capabilities/sshd/host-identity",
            token,
            json_body=identity.model_dump(mode="json", by_alias=True),
        )

    # --- headless drive (slice 075) — the buffered ops; the response SSE is streamed by
    # SessionService on a dedicated client, not through this buffered client.

    async def create_headless(
        self, pod_ip: str, token: str, request: HeadlessCreateRequest | None
    ) -> StatusSnapshot:
        # Pure passthrough: the chosen create fields ride as the camelCase body; with no request
        # the call carries no body (all defaults).
        body = request.model_dump(by_alias=True, exclude_none=True) if request is not None else None
        resp = await self._request("POST", pod_ip, "/sessions/headless", token, json_body=body)
        return StatusSnapshot.model_validate(resp.json())

    async def send_headless(self, pod_ip: str, token: str, name: str, message: str) -> None:
        # 202 with no body; the worker flips the session busy synchronously. A worker 409
        # session-busy raises through _request's raise_for_status → SessionService maps it to 409.
        await self._request(
            "POST",
            pod_ip,
            f"/sessions/headless/{quote(name, safe='')}/messages",
            token,
            json_body={"message": message},
        )

    async def get_session_log(
        self, pod_ip: str, token: str, name: str, head: int | None, tail: int | None
    ) -> SessionLogResponse:
        params: dict[str, object] = {}
        if head is not None:
            params["head"] = head
        if tail is not None:
            params["tail"] = tail
        resp = await self._request(
            "GET",
            pod_ip,
            f"/sessions/headless/{quote(name, safe='')}/log",
            token,
            params=params or None,
        )
        return SessionLogResponse.model_validate(resp.json())

    async def interrupt_headless(self, pod_ip: str, token: str, name: str) -> None:
        await self._request(
            "POST", pod_ip, f"/sessions/headless/{quote(name, safe='')}/interrupt", token
        )

    async def get_session_status(
        self, pod_ip: str, token: str, name: str, wait_ms: int | None
    ) -> StatusSnapshot:
        # Unified (both kinds). waitMs is a light wake-on-idle the worker caps at 10 s, safely
        # under this client's 15 s read timeout — so it stays a normal buffered call.
        params = {"waitMs": wait_ms} if wait_ms is not None else None
        resp = await self._request(
            "GET", pod_ip, f"/sessions/{quote(name, safe='')}", token, params=params
        )
        return StatusSnapshot.model_validate(resp.json())

    # --- projects (slice 076) — the env-wide project list + `kc project <verb>` runner; the
    # worker owns the multi-repo fan-out, so both are plain buffered calls.

    async def list_projects(self, pod_ip: str, token: str) -> ProjectListResponse:
        resp = await self._request("GET", pod_ip, "/projects", token)
        return ProjectListResponse.model_validate(resp.json())

    async def run_project_command(
        self, pod_ip: str, token: str, verb: str, project: str | None
    ) -> ProjectCommandResult:
        # Pure passthrough: the optional component selector rides as ``{"project": value}``; with
        # none chosen the call carries no body (= all components). The ``{verb}`` is proxied
        # one-for-one — an unknown verb is the worker's 404, not validated here. A command that
        # RUNS but FAILS is a normal 200 result (ok=false), so raise_for_status never fires on it.
        body = {"project": project} if project is not None else None
        resp = await self._request(
            "POST", pod_ip, f"/projects/{quote(verb, safe='')}", token, json_body=body
        )
        return ProjectCommandResult.model_validate(resp.json())
