"""The adapter's calls into the controller REST API (surface ①).

The MCP adapter is the bot's structural twin (D043/D151): a second north client of the
controller boundary. Every tool action is a call here — the adapter has no business logic of
its own; it reaches environments, projects (Task 05), and sessions (Task 06) **only** via
surface ①, never the worker directly (CT-19). The client returns the shared ``kubecoder_contracts``
wire models verbatim (CT-21) and turns any non-2xx ``application/problem+json`` body into a
:class:`ControllerError` carrying the parsed :class:`~kubecoder_contracts.Problem`; the tool layer
maps that onto an MCP tool error the calling LLM sees as the tool's own rejection.

This mirrors ``bot/src/kubecoder_bot/controller_client.py`` in shape but is a **separate** client:
the adapter carries its own (it also grows the project methods, Task 05, and the session/drive
methods, Task 06, the bot never gets — and it must not import ``kubecoder_bot``). ``DELETE`` of an
already-gone env is success (the controller returns 404 and treats 404-on-delete as done), so
:meth:`delete_environment` swallows it and returns ``None``.
"""

from __future__ import annotations

import httpx

from kubecoder_contracts import (
    CreateEnvironmentRequest,
    DeadWeightKind,
    Environment,
    EnvStatus,
    Problem,
    ProjectCommandRequest,
    ProjectCommandResult,
    ProjectListResponse,
    RenameEnvironmentRequest,
    RepoCleanupRequest,
    SyncMode,
    SyncRequest,
    SyncResult,
)

# The default buffered client's timeout. Mirrors the bot's CONTROLLER_TIMEOUT_SECONDS: fine for the
# fast env endpoints (and the fast list_projects GET). (Task 06's response long-poll adds its own
# DEDICATED streaming client alongside this one — it must not ride this 15s ceiling.)
CONTROLLER_TIMEOUT_SECONDS = 15.0

# The dedicated long-read timeout the project run-verbs (build / test / lint / setup) ride. The
# controller holds `POST .../projects/{verb}` open until the worker returns one buffered JSON body,
# up to its own 600s read ceiling (`PROJECT_COMMAND_TIMEOUT` in the controller). The adapter sits
# one hop north of that same buffered call, so its read ceiling must clear the controller's —
# else a real build aborts at 15s and surfaces as a spurious `503 controller-unreachable`. Only
# `read` is long; connect/write/pool stay short. Wired onto `context.project_controller`.
PROJECT_COMMAND_TIMEOUT = httpx.Timeout(connect=5.0, read=630.0, write=5.0, pool=5.0)


class ControllerError(Exception):
    """A controller call returned a problem+json error (or the controller was unreachable). Carries
    the parsed :class:`~kubecoder_contracts.Problem` so the tool layer can surface a clean,
    LLM-facing rejection (admission 409, env-not-running 409, validation 422, name-conflict 409,
    …)."""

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
            # A transport failure (connection refused, DNS failure, a read-timeout on the client
            # timeout — the httpx.RequestError family) never produced an HTTP status, so it can't go
            # through _error. Wrap it into a ControllerError so a controller that is down /
            # unreachable surfaces as a clean tool error via the same path as a genuine problem+json
            # refusal, rather than a bare httpx traceback (the bot idiom). This client is the single
            # place HTTP-to-controller logic lives, so the wrap belongs here.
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
        :class:`Problem` the tool layer can present as a tool error."""
        problem = Problem(
            type="controller-unreachable",
            title="Controller unreachable",
            status=503,
            detail="Couldn't reach the controller — please try again in a moment.",
        )
        return ControllerError(503, problem)

    # --- environments ------------------------------------------------------------------

    async def list_environments(
        self, status: EnvStatus | None = None, repo: str | None = None
    ) -> list[Environment]:
        params: dict[str, str] = {}
        if status is not None:
            params["status"] = status.value
        if repo is not None:
            params["repo"] = repo
        resp = await self._request("GET", "/environments", params=params or None)
        return [Environment.model_validate(item) for item in resp.json()["items"]]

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

    async def rename_environment(self, env_id: str, name: str) -> Environment:
        """Set / change / clear an env's display name. The empty string is sent verbatim for a clear
        — the controller trims and treats whitespace-only as a clear. Returns the updated
        :class:`Environment`; a duplicate raises a ``ControllerError`` whose ``problem.type`` is the
        literal ``"name-conflict"`` slug."""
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

    async def sync_environment(self, env_id: str, mode: SyncMode) -> SyncResult:
        """Reconcile the env to its on-disk manifest. The ``mode`` is always sent explicitly. A
        non-2xx raises a ``ControllerError`` (a ``409 restart-required`` is NOT swallowed — the
        caller branches on the problem ``type`` slug)."""
        body = SyncRequest(mode=mode).model_dump(by_alias=True)
        resp = await self._request("POST", f"/environments/{env_id}/sync", json=body)
        return SyncResult.model_validate(resp.json())

    async def cleanup_repo(self, env_id: str, kind: DeadWeightKind, location: str) -> Environment:
        """Delete one reported dead-weight repo copy. The ``kind`` + ``location`` pair the
        controller reported is round-tripped verbatim. Returns the updated :class:`Environment` (the
        cleaned copy no longer reported); a ``409`` (target not dead weight / stale) is NOT
        swallowed."""
        body = RepoCleanupRequest(kind=kind, location=location).model_dump(by_alias=True)
        resp = await self._request("POST", f"/environments/{env_id}/repos/cleanup", json=body)
        return Environment.model_validate(resp.json())

    # --- projects ----------------------------------------------------------------------

    async def list_projects(self, env_id: str) -> ProjectListResponse:
        """List the env's projects (surface ① ``GET .../projects``). A fast buffered GET — rides the
        default 15s client; returns the :class:`ProjectListResponse` verbatim."""
        resp = await self._request("GET", f"/environments/{env_id}/projects")
        return ProjectListResponse.model_validate(resp.json())

    async def run_project_command(
        self, env_id: str, verb: str, project: str | None
    ) -> ProjectCommandResult:
        """Run ``kc project <verb>`` in the env (surface ① ``POST .../projects/{verb}``). The
        optional ``project`` selector rides as ``{"project": ...}``; absent ⇒ **all** components (no
        body). A command that RUNS but FAILS is a normal result (``ok=False``, nonzero exit code),
        NOT a ``ControllerError`` — only infra failures (env-not-running / unreachable / unknown
        verb or component) raise. This is a **buffered, minutes-long** call, so issue it on the
        dedicated long-read client (``context.project_controller``), never the default 15s one, else
        a real build aborts at 15s as a spurious ``503 controller-unreachable``."""
        body = (
            ProjectCommandRequest(project=project).model_dump(by_alias=True)
            if project is not None
            else None
        )
        resp = await self._request("POST", f"/environments/{env_id}/projects/{verb}", json=body)
        return ProjectCommandResult.model_validate(resp.json())
