"""The bot's calls into the controller REST API (surface ①).

Every operator action is a call here — the bot has no business logic of its own
(D017/D040). The client returns the shared wire-contract models verbatim, and turns any
non-2xx ``application/problem+json`` body into a :class:`ControllerError` carrying the
parsed :class:`~kubecoder_contracts.Problem`, so the dispatcher can render synchronous
admission/validation refusals as a banner on the view (R6).

``DELETE`` of an already-gone env is treated as success (the controller returns 404 and
the bot treats 404-on-delete as done — controller-api.md), so :meth:`delete_environment`
swallows it and returns ``None``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from kubecoder_contracts import (
    CapacityView,
    ClientItem,
    ControllerAddress,
    CreateEnvironmentRequest,
    Environment,
    EnvironmentListResponse,
    EnvStatus,
    ListResponse,
    Problem,
    RenameEnvironmentRequest,
    RepoCleanupResult,
    RepoItem,
    ScoredRepoItem,
    SessionCwdsResponse,
    SessionOpResult,
    SessionStartRequest,
    Timer,
    TunnelStatus,
)

CONTROLLER_TIMEOUT_SECONDS = 15.0

# The fleet stream is long-lived, so it cannot run under the request timeout above: the read budget
# is ~3× the stream's own 20s keepalive, so a stalled or half-open socket trips
# ``httpx.ReadTimeout`` and reconnects, while a healthy idle stream never does.
STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=5.0, pool=5.0)


async def _sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    """The response's text lines, split on LF alone with a trailing CR stripped: the controller's
    JSON writes U+0085 raw, which ``aiter_lines`` (``str.splitlines`` semantics) would take for a
    line end."""
    pending = b""
    async for chunk in response.aiter_bytes():
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for raw in lines:
            yield raw.decode("utf-8", errors="replace").removesuffix("\r")
    if pending:
        yield pending.decode("utf-8", errors="replace").removesuffix("\r")


class ControllerError(Exception):
    """A controller call returned a problem+json error. Carries the parsed problem so the
    bot can render the refusal as a banner (admission 409, namespace 403, validation 422, …)."""

    def __init__(self, status: int, problem: Problem) -> None:
        self.status = status
        self.problem = problem
        super().__init__(f"{status} {problem.type}: {problem.title}")


class ControllerClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, token: str | None) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._token = token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    async def _request(
        self, method: str, path: str, *, params: dict | None = None, json: dict | None = None
    ) -> httpx.Response:
        try:
            resp = await self._client.request(
                method,
                f"{self._base}{path}",
                params=params,
                json=json,
                headers=self._headers(),
            )
        except httpx.RequestError as exc:
            # A transport failure (connection refused, DNS failure, a read-timeout on the 15s
            # client timeout — the httpx.RequestError family) never produced an HTTP status, so
            # it can't go through _error. Wrap it here into a ControllerError so a controller that
            # is down / unreachable renders via the same _refuse banner as a genuine
            # problem+json refusal (R1), rather than surfacing a bare httpx traceback. This client
            # is the single place HTTP-to-controller logic lives, so the wrap belongs here.
            raise self._transport_error() from exc
        if resp.status_code >= 400:
            raise self._error(resp)
        return resp

    @staticmethod
    def _error(resp: httpx.Response) -> ControllerError:
        try:
            problem = Problem.model_validate(resp.json())
        except Exception:  # noqa: BLE001 — non-problem body (e.g. a proxy error); synthesise one
            problem = Problem(
                type="internal", title=resp.reason_phrase or "error", status=resp.status_code
            )
        return ControllerError(resp.status_code, problem)

    @staticmethod
    def _transport_error() -> ControllerError:
        """Synthesise the refusal for an ``httpx`` transport failure (controller down / unreachable
        / timed out) — no status was returned, so mirror :meth:`_error` with a synthesised
        :class:`Problem` the ``refusal`` renderer can present as a banner (R1)."""
        problem = Problem(
            type="controller-unreachable",
            title="Controller unreachable",
            status=503,
            detail="Couldn't reach the controller — please try again in a moment.",
        )
        return ControllerError(503, problem)

    # --- the fleet stream -------------------------------------------------------------

    @asynccontextmanager
    async def open_stream(self) -> AsyncIterator[AsyncIterator[str]]:
        """Open the fleet stream (``GET /stream``) and yield its SSE text lines.

        ``httpx`` does not parse SSE, so the caller is handed lines and frames them itself. A
        non-2xx — a refused bearer — raises ``httpx.HTTPStatusError`` rather than this client's
        ``ControllerError``: the subscriber reconnects on every failure alike and has no operator
        to render a refusal to."""
        async with self._client.stream(
            "GET",
            f"{self._base}/stream",
            headers={**self._headers(), "Accept": "text/event-stream"},
            timeout=STREAM_TIMEOUT,
        ) as response:
            response.raise_for_status()
            yield _sse_lines(response)

    # --- environments ------------------------------------------------------------------

    async def list_environments(
        self, status: EnvStatus | None = None, repo: str | None = None
    ) -> EnvironmentListResponse:
        """The fleet route's whole envelope — the projected ``items`` and the ``unprojectable``
        env-ids, whose record is on the share but whose projection faulted (controller-api.md).

        The envelope is returned rather than its items because a caller that derives departures by
        diffing what it holds against ``items`` alone reads a one-shot read fault as a deletion;
        the second class is what it subtracts."""
        params: dict[str, str] = {}
        if status is not None:
            params["status"] = status.value
        if repo is not None:
            params["repo"] = repo
        resp = await self._request("GET", "/environments", params=params or None)
        return EnvironmentListResponse.model_validate(resp.json())

    async def get_environment(self, env_id: str) -> Environment:
        resp = await self._request("GET", f"/environments/{env_id}")
        return Environment.model_validate(resp.json())

    async def create_environment(self, repo: str) -> Environment:
        body = CreateEnvironmentRequest(repo=repo).model_dump(by_alias=True)
        resp = await self._request("POST", "/environments", json=body)
        return Environment.model_validate(resp.json())

    async def stop_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/stop")
        return Environment.model_validate(resp.json())

    async def kill_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/kill")
        return Environment.model_validate(resp.json())

    async def start_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/start")
        return Environment.model_validate(resp.json())

    async def reset_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/reset")
        return Environment.model_validate(resp.json())

    async def restart_environment(self, env_id: str) -> Environment:
        """Apply the env's on-disk config by recreating its pod — a bodyless POST answering the
        pre-bring-up snapshot, like the other lifecycle verbs. A refused restart (422 invalid
        config, 503 catalog, 409 not-running / admission) raises ``ControllerError``, which the
        generic refusal renderer prints with its title and detail."""
        resp = await self._request("POST", f"/environments/{env_id}/restart")
        return Environment.model_validate(resp.json())

    async def rename_environment(self, env_id: str, name: str) -> Environment:
        """Set / change / clear an env's display name (BT-06). The empty string is sent verbatim
        for a clear — the controller trims and treats whitespace-only as a clear. Returns the
        updated :class:`Environment` (carrying the new ``name``); a duplicate raises a
        ``ControllerError`` whose ``problem.type`` is the literal ``"name-conflict"`` slug."""
        body = RenameEnvironmentRequest(name=name).model_dump(by_alias=True)
        resp = await self._request("POST", f"/environments/{env_id}/rename", json=body)
        return Environment.model_validate(resp.json())

    async def delete_environment(self, env_id: str) -> Environment | None:
        """Delete an env. An already-gone env (404) is success → returns ``None``."""
        try:
            resp = await self._request("DELETE", f"/environments/{env_id}")
        except ControllerError as exc:
            if exc.status == 404:
                return None
            raise
        return Environment.model_validate(resp.json())

    async def cleanup_repo(self, env_id: str) -> RepoCleanupResult:
        """Remove **all** of the env's dead-weight repo copies (EP-01). The action is env-level and
        takes **no request body** — the controller re-detects the copies and deletes every one it
        currently reports, so there is nothing for the caller to select — matching the bodyless
        idiom of the other POST lifecycle ops above. Returns the updated environment (the cleaned
        copies no longer reported) with the copies removed; an env with no dead weight is also a
        ``200`` with the env unchanged, since "nothing to remove" is a success. A non-2xx raises a
        ``ControllerError`` (a ``409`` — at least one copy's location the controller refuses to
        delete — is NOT swallowed here, so it is bannered on the alert)."""
        resp = await self._request("POST", f"/environments/{env_id}/repos/cleanup")
        return RepoCleanupResult.model_validate(resp.json())

    # --- code-tunnel -------------------------------------------------------------------

    async def start_tunnel(self, env_id: str) -> TunnelStatus:
        resp = await self._request("POST", f"/environments/{env_id}/tunnel")
        return TunnelStatus.model_validate(resp.json())

    # --- sessions ----------------------------------------------------------------------

    async def list_session_cwds(self, env_id: str) -> list[str]:
        """The env's launch-cwd candidates — ordered ``/work``-relative path strings (primary
        repo first). Unwraps the response envelope to a plain list."""
        resp = await self._request("GET", f"/environments/{env_id}/sessions/cwds")
        return SessionCwdsResponse.model_validate(resp.json()).cwds

    async def start_session(self, env_id: str, cwd: str | None = None) -> SessionOpResult:
        """Start a new session. ``cwd=None`` sends no body (launch in the env's configured cwd,
        byte-for-byte today's cwd-less behaviour); a chosen ``cwd`` is sent as the
        :class:`SessionStartRequest` body so the worker launches the session there (D104)."""
        body = (
            SessionStartRequest(cwd=cwd).model_dump(by_alias=True, exclude_none=True)
            if cwd is not None
            else None
        )
        resp = await self._request("POST", f"/environments/{env_id}/sessions", json=body)
        return SessionOpResult.model_validate(resp.json())

    async def stop_session(self, env_id: str, name: str) -> None:
        await self._request("DELETE", f"/environments/{env_id}/sessions/{name}")

    # --- repos -------------------------------------------------------------------------

    async def recent_repos(self) -> list[RepoItem]:
        resp = await self._request("GET", "/repos/recent")
        return [RepoItem.model_validate(item) for item in resp.json()["items"]]

    async def search_repos(self, q: str) -> list[ScoredRepoItem]:
        resp = await self._request("GET", "/repos", params={"q": q})
        return [ScoredRepoItem.model_validate(item) for item in resp.json()["items"]]

    # --- clients (the named holders of a surface-① credential) --------------------------
    #
    # Two calls, deliberately: list and revoke. There is no mint call here and there must not be —
    # a minted credential is displayable exactly once (D224), so a bot control that minted one
    # would write it into Telegram history. Minting is route-only (187).

    async def list_clients(self) -> list[ClientItem]:
        """Every named client of surface ① — chart-provisioned and store-minted alike — each
        carrying the ``source`` that says which it is. Unwraps the envelope to a plain list."""
        resp = await self._request("GET", "/clients")
        return ListResponse[ClientItem].model_validate(resp.json()).items

    async def revoke_client(self, name: str) -> None:
        """Revoke a minted client's credential: the record leaves the store, so the credential
        fails the very next request. A ``204`` with no body. Deliberately **not** the
        404-is-success case :meth:`delete_environment` carries — a name with no record (404) and a
        chart-provisioned one (409) both raise ``ControllerError`` and render as refusals, because
        either means the screen the operator tapped no longer describes the store."""
        await self._request("DELETE", f"/clients/{name}")

    # --- client enrollment: the operator's answer (187) ---------------------------------
    #
    # The bot answers a parked enrollment request and does nothing else with it. The credential the
    # approval mints never comes back here — it waits for the asking machine's own unauthenticated
    # poll, which burns it — so nothing in this section can put a credential into Telegram history,
    # and the status route is deliberately absent: a bot poll would burn that one handoff.

    async def _answer_enrollment(self, request_id: str, answer: str) -> bool:
        """POST one of the two guarded answer routes. ``True`` when this call resolved the request;
        ``False`` on the ``404`` the controller answers once it no longer holds it as pending —
        answered from another chat's copy of the same prompt, or expired past its TTL. That is a
        terminal outcome of the flow, not a refusal to banner, so it is translated
        here rather than raised (the shape :meth:`delete_environment` uses for an already-gone env).
        Every other status raises."""
        try:
            await self._request("POST", f"/clients/enrollments/{request_id}/{answer}")
        except ControllerError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def approve_enrollment(self, request_id: str) -> bool:
        """Approve a parked enrollment request: the controller mints the credential for the name
        the request carries and stores its hash, replacing any record that name already held."""
        return await self._answer_enrollment(request_id, "approve")

    async def deny_enrollment(self, request_id: str) -> bool:
        """Deny a parked enrollment request. Nothing is minted, and the client learns ``denied``
        rather than ``gone`` on its next poll."""
        return await self._answer_enrollment(request_id, "deny")

    # --- timers (per-project scheduled prompts, 228) ------------------------------------
    #
    # Two calls: delete and run now. There is no list or get — the bot holds every timer from the
    # fleet stream's timer channel — and no create: a prompt is not authored on a phone.

    async def delete_timer(self, timer_id: str) -> None:
        """Delete a timer — a ``204`` with no body. Deliberately **not** the 404-is-success case
        :meth:`delete_environment` carries: an unknown id (404) raises ``ControllerError`` and
        renders as a refusal, because the screen the operator tapped no longer describes the
        timers."""
        await self._request("DELETE", f"/timers/{timer_id}")

    async def run_timer(self, timer_id: str) -> Timer:
        """Start an extra run of the timer now — a ``202`` answering the timer with ``running``
        set. A run already in flight is a ``409`` and raises ``ControllerError``, which the
        dispatcher renders as the refusal."""
        resp = await self._request("POST", f"/timers/{timer_id}/run")
        return Timer.model_validate(resp.json())

    # --- KubeCoder's own address ---------------------------------------------------------

    async def address(self) -> ControllerAddress:
        """What KubeCoder itself is reached at, the manual's address with it — each null while it
        has none."""
        resp = await self._request("GET", "/address")
        return ControllerAddress.model_validate(resp.json())

    # --- capacity ----------------------------------------------------------------------

    async def capacity(self) -> CapacityView:
        resp = await self._request("GET", "/capacity")
        return CapacityView.model_validate(resp.json())
