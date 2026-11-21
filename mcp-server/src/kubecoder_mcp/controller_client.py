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

from dataclasses import dataclass

import httpx

from kubecoder_contracts import (
    CONTENT_SHA256_HEADER,
    ENV_WAIT_OUTCOME_HEADER,
    CreateEnvironmentRequest,
    CreatePromptRunRequest,
    CreateTimerRequest,
    Environment,
    EnvironmentListResponse,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
    FileFindResult,
    FileListing,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    ImageDrift,
    ListResponse,
    MessageEvent,
    Problem,
    ProjectCommandRequest,
    ProjectCommandResult,
    ProjectListResponse,
    PromptRunAccepted,
    RenameEnvironmentRequest,
    RepoCleanupResult,
    ResultEvent,
    SessionListResponse,
    SessionLogResponse,
    SessionOpResult,
    SessionStartRequest,
    StatusSnapshot,
    Timer,
    TimerLog,
    TimerLogRecord,
)

from .waits import WAIT_MS_DEFAULT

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

# The dedicated streaming timeout the headless response long-poll (`get_session_response`) rides —
# a MIRROR of the controller's `STREAM_TIMEOUT` (`controller/.../notifications.py`). The worker
# holds the response SSE open indefinitely, emitting a `: keepalive` heartbeat every 20s; the
# controller's streaming proxy imposes no total ceiling. So the ONE interface constraint on the
# adapter is that its own `read` timeout must exceed the 20s heartbeat cadence — else a
# quiet-but-alive turn dies between heartbeats. 60s read (≈3× the heartbeat) with no total timeout
# clears it while `waitMs` may be arbitrarily large. Wired onto
# `context.sessions_stream_controller`; NEVER share the 15s buffered client, which would kill the
# stream (CT-30 mirror).
RESPONSE_STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=5.0, pool=5.0)

# The dedicated long-read timeout an environment call carrying `wait=ready|settled` rides (slice
# 216). That call is BUFFERED — the controller holds it, nothing on the wire, until the env reaches
# the level or the budget expires — so, unlike the response stream, the ceiling must clear the whole
# wait. Every hop is looser than the one it wraps, so ① is what answers a long wait: ① caps at 3600s
# (`MAX_WAIT_MS`), the controller pod's ingress sidecar at 3900s, this client at 3960s. Ridden ONLY
# by a call that actually waits — on `wait=none` the env tools stay on the 15s client, where an
# unreachable controller is reported in seconds instead of an hour. Wired onto
# `context.env_wait_controller`.
ENV_WAIT_TIMEOUT = httpx.Timeout(connect=5.0, read=3960.0, write=5.0, pool=5.0)


class ControllerError(Exception):
    """A controller call returned a problem+json error (or the controller was unreachable). Carries
    the parsed :class:`~kubecoder_contracts.Problem` so the tool layer can surface a clean,
    LLM-facing rejection (admission 409, env-not-running 409, validation 422, name-conflict 409,
    …)."""

    def __init__(self, status: int, problem: Problem) -> None:
        self.status = status
        self.problem = problem
        super().__init__(f"{status} {problem.type}: {problem.title}")


@dataclass(frozen=True)
class FileBytes:
    """A file read's answer: the raw bytes and ①'s ``KubeCoder-Content-Sha256`` of them."""

    content: bytes
    sha256: str


@dataclass(frozen=True)
class ResponseRead:
    """A response long-poll's answer: the ``message`` frames read, in stream order, and the
    terminal :class:`ResultEvent` — ``None`` when the wait expired (``incomplete``) or the stream
    ended with no terminal frame."""

    messages: tuple[MessageEvent, ...]
    result: ResultEvent | None


@dataclass(frozen=True)
class EnvOpReply:
    """A create / start / reset / restart's answer: ①'s ``Environment`` and, on a call that held a
    ``wait``, its ``KubeCoder-Wait`` header — ``None`` on a call that did not wait, which ① answers
    with no such header."""

    environment: Environment
    wait_outcome: EnvWaitOutcome | None


class ControllerClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, token: str | None) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._token = token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        try:
            resp = await self._client.request(
                method,
                f"{self._base}{path}",
                params=params,
                json=json,
                content=content,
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

    @staticmethod
    def _wait_params(wait: EnvWait, wait_ms: int) -> dict[str, object]:
        """The `wait`/`waitMs` query pair ① holds the call on (controller-api.md), or **nothing**
        for `wait=none` — the route's own default, so a call that does not wait goes on the wire
        exactly as it did before the wait existed. ``wait_ms`` arrives clamped by the tool layer."""
        return {} if wait is EnvWait.none else {"wait": wait.value, "waitMs": wait_ms}

    @staticmethod
    def _env_op_reply(resp: httpx.Response, wait: EnvWait) -> EnvOpReply:
        outcome = (
            None if wait is EnvWait.none else EnvWaitOutcome(resp.headers[ENV_WAIT_OUTCOME_HEADER])
        )
        return EnvOpReply(Environment.model_validate(resp.json()), outcome)

    async def list_environments(
        self,
        status: EnvStatus | None = None,
        repo: str | None = None,
        managed_by: str | None = None,
    ) -> EnvironmentListResponse:
        """The fleet route's whole envelope — the projected ``items`` and the ``unprojectable``
        env-ids, whose record is on the share but whose projection faulted (controller-api.md).
        ``items`` alone is a fleet one short of what the share holds."""
        params: dict[str, str] = {}
        if status is not None:
            params["status"] = status.value
        if repo is not None:
            params["repo"] = repo
        if managed_by is not None:
            params["managedBy"] = managed_by
        resp = await self._request("GET", "/environments", params=params or None)
        return EnvironmentListResponse.model_validate(resp.json())

    async def get_environment(
        self, env_id: str, wait: EnvWait = EnvWait.none, wait_ms: int = WAIT_MS_DEFAULT
    ) -> Environment:
        """The env's current state, optionally held until it reaches `wait`. A held call MUST ride
        the dedicated long-read client (``ENV_WAIT_TIMEOUT``) — on the default 15s one a healthy
        wait dies mid-flight as a spurious ``503 controller-unreachable``."""
        params = self._wait_params(wait, wait_ms)
        resp = await self._request("GET", f"/environments/{env_id}", params=params or None)
        return Environment.model_validate(resp.json())

    async def get_image_drift(self, env_id: str) -> ImageDrift:
        """The env's live pod's digest-composed images whose tag has moved on, and those whose tag
        the registry did not answer for. ① asks the registry on every call, under a 5s budget."""
        resp = await self._request("GET", f"/environments/{env_id}/image-drift")
        return ImageDrift.model_validate(resp.json())

    async def create_environment(
        self,
        repo: str,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = WAIT_MS_DEFAULT,
        *,
        managed: bool = False,
        name: str | None = None,
    ) -> EnvOpReply:
        body = CreateEnvironmentRequest(repo=repo, managed=managed, name=name).model_dump(
            by_alias=True
        )
        params = self._wait_params(wait, wait_ms)
        resp = await self._request("POST", "/environments", params=params or None, json=body)
        return self._env_op_reply(resp, wait)

    async def stop_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/stop")
        return Environment.model_validate(resp.json())

    async def kill_environment(self, env_id: str) -> Environment:
        resp = await self._request("POST", f"/environments/{env_id}/kill")
        return Environment.model_validate(resp.json())

    async def start_environment(
        self, env_id: str, wait: EnvWait = EnvWait.none, wait_ms: int = WAIT_MS_DEFAULT
    ) -> EnvOpReply:
        params = self._wait_params(wait, wait_ms)
        resp = await self._request("POST", f"/environments/{env_id}/start", params=params or None)
        return self._env_op_reply(resp, wait)

    async def reset_environment(
        self, env_id: str, wait: EnvWait = EnvWait.none, wait_ms: int = WAIT_MS_DEFAULT
    ) -> EnvOpReply:
        params = self._wait_params(wait, wait_ms)
        resp = await self._request("POST", f"/environments/{env_id}/reset", params=params or None)
        return self._env_op_reply(resp, wait)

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

    async def restart_environment(
        self, env_id: str, wait: EnvWait = EnvWait.none, wait_ms: int = WAIT_MS_DEFAULT
    ) -> EnvOpReply:
        """Apply the env's on-disk config by recreating its pod — a bodyless POST answering the
        pre-bring-up snapshot, or, under a ``wait``, the pod this restart brought up: ① anchors the
        predicate to the bring-up the call scheduled, so the pre-restart snapshot (still `running`
        while the old pod terminates) can never satisfy it. A refusal (422 invalid config, 503
        catalog, 409 not-running / admission) raises a ``ControllerError``, which the tool layer
        renders title + detail."""
        params = self._wait_params(wait, wait_ms)
        resp = await self._request("POST", f"/environments/{env_id}/restart", params=params or None)
        return self._env_op_reply(resp, wait)

    async def cleanup_repo(self, env_id: str) -> RepoCleanupResult:
        """Delete ALL the dead-weight repo copies the env currently reports — a bodyless bulk POST
        with no per-copy selector. The controller re-detects before removing, so nothing outside the
        current report is touched, and having nothing to remove is a success, not an error. Returns
        the updated environment (``cleanupPending`` false once the copies are gone) with the copies
        removed. A ``409`` — a copy the delete guard refuses, e.g. a path escaping the env tree — is
        NOT swallowed."""
        resp = await self._request("POST", f"/environments/{env_id}/repos/cleanup")
        return RepoCleanupResult.model_validate(resp.json())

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

    # --- files -------------------------------------------------------------------------

    async def read_file(self, env_id: str, path: str) -> FileBytes:
        """The raw bytes of the file at the in-pod ``path`` and their SHA-256, read off the share
        whether or not the env runs; a file over ①'s 16 MiB cap is a ``413 file-too-large``."""
        resp = await self._request("GET", f"/environments/{env_id}/file", params={"path": path})
        return FileBytes(resp.content, resp.headers[CONTENT_SHA256_HEADER])

    async def write_file(
        self, env_id: str, path: str, content: bytes, expected_sha256: str | None
    ) -> str:
        """Write ``content`` as the whole file at ``path``, creating it and its missing parents,
        and return the SHA-256 ① reports for the bytes written. With ``expected_sha256`` the file
        must exist and hold exactly those bytes, else a ``409 conflict`` and nothing is written."""
        params = {"path": path}
        if expected_sha256 is not None:
            params["expectedSha256"] = expected_sha256
        resp = await self._request(
            "PUT", f"/environments/{env_id}/file", params=params, content=content
        )
        return resp.headers[CONTENT_SHA256_HEADER]

    async def delete_file(self, env_id: str, path: str) -> None:
        """Delete the one file at ``path``. Unlike an env's delete, nothing there (404) raises."""
        await self._request("DELETE", f"/environments/{env_id}/file", params={"path": path})

    async def list_files(self, env_id: str, path: str, offset: int, limit: int) -> FileListing:
        """One page of the directory at ``path``, directories first. ``limit`` arrives clamped by
        the tool layer: ① refuses one over its maximum."""
        params = {"path": path, "offset": offset, "limit": limit}
        resp = await self._request("GET", f"/environments/{env_id}/files", params=params)
        return FileListing.model_validate(resp.json())

    async def find_files(
        self, env_id: str, pattern: str, offset: int, limit: int
    ) -> FileFindResult:
        """One page of the files whose absolute in-pod path matches the glob ``pattern``.
        ``limit`` arrives clamped by the tool layer: ① refuses one over its maximum."""
        params = {"pattern": pattern, "offset": offset, "limit": limit}
        resp = await self._request("GET", f"/environments/{env_id}/files/find", params=params)
        return FileFindResult.model_validate(resp.json())

    # --- timers ------------------------------------------------------------------------

    async def list_timers(self, repo: str | None = None) -> list[Timer]:
        """Every project's timers in creation order, or only ``repo``'s (compared by slug)."""
        params = {"repo": repo} if repo is not None else None
        resp = await self._request("GET", "/timers", params=params)
        return ListResponse[Timer].model_validate(resp.json()).items

    async def get_timer(self, timer_id: str) -> Timer:
        resp = await self._request("GET", f"/timers/{timer_id}")
        return Timer.model_validate(resp.json())

    async def create_timer(self, request: CreateTimerRequest) -> Timer:
        """Create a timer for the project ``request.repo`` names. An absent optional stays off the
        wire; ① applies every content rule, the one-of ``at`` / ``cron`` included."""
        body = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        resp = await self._request("POST", "/timers", json=body)
        return Timer.model_validate(resp.json())

    async def delete_timer(self, timer_id: str) -> None:
        """Delete a timer. Unlike an env's delete, an unknown id (404) raises."""
        await self._request("DELETE", f"/timers/{timer_id}")

    async def get_timer_log(self, timer_id: str, record: TimerLogRecord | None) -> TimerLog:
        """The condensed log of the run behind the timer's ``record``, else behind its later one;
        a timer with no such run is a ``404``."""
        params = {"record": record.value} if record is not None else None
        resp = await self._request("GET", f"/timers/{timer_id}/log", params=params)
        return TimerLog.model_validate(resp.json())

    async def run_timer(self, timer_id: str) -> Timer:
        """Start an extra run of the timer now (``202``); a run already in flight is a ``409``."""
        resp = await self._request("POST", f"/timers/{timer_id}/run")
        return Timer.model_validate(resp.json())

    # --- prompt runs -------------------------------------------------------------------

    async def run_prompt(self, request: CreatePromptRunRequest) -> PromptRunAccepted:
        """Start a prompt run in the project ``request.repo`` names (``202``), answered at once with
        its id. An absent optional stays off the wire; ① applies every content rule."""
        body = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        resp = await self._request("POST", "/prompt-runs", json=body)
        return PromptRunAccepted.model_validate(resp.json())

    # --- sessions (shared lifecycle) ---------------------------------------------------

    async def list_sessions(self, env_id: str) -> SessionListResponse:
        """List the env's sessions, both kinds (surface ① ``GET .../sessions``). Each
        :class:`SessionView` carries the ``mode`` discriminator + the coarse ``state`` liveness."""
        resp = await self._request("GET", f"/environments/{env_id}/sessions")
        return SessionListResponse.model_validate(resp.json())

    async def start_session(
        self, env_id: str, cwd: str | None, initial_prompt: str | None
    ) -> SessionOpResult:
        """Start an **interactive** session (surface ① ``POST .../sessions``). ``cwd`` — already
        resolved from the tool's ``project?``/``cwd?`` — and ``initial_prompt``, the first user turn
        the worker hands the launched session, ride as the camelCase body; with neither set the call
        carries no body at all (the worker launches in the env's configured cwd with no first turn).
        The usable handle is the returned ``name`` (NOT the interactive-UUID ``session_id``
        field)."""
        body = SessionStartRequest(cwd=cwd, initial_prompt=initial_prompt).model_dump(
            by_alias=True, exclude_none=True
        )
        resp = await self._request("POST", f"/environments/{env_id}/sessions", json=body or None)
        return SessionOpResult.model_validate(resp.json())

    async def create_headless_session(
        self,
        env_id: str,
        cwd: str | None,
        resume: str | None,
        agent: str | None,
        model: str | None,
        reasoning_effort: str | None,
        env_vars: list[str],
        sandbox: bool,
        sandbox_writable_dirs: list[str],
        sandbox_read_only_cwd: bool,
        disable_fleet_admin: bool,
    ) -> StatusSnapshot:
        """Create a **headless** session (surface ① ``POST .../sessions/headless``). The create
        knobs the fleet surface exposes — ``cwd``, ``resume`` (the prior conversation id the worker
        hands ``claude`` as ``--resume``), ``agent``, ``model``, ``reasoning_effort``, the
        ``NAME=VALUE`` ``env_vars`` pass-through, the three sandbox knobs and
        ``disable_fleet_admin`` — ride as the camelCase body; a create that asks for none of them
        carries no body at all. Returns the create :class:`StatusSnapshot`,
        whose ``agent`` / ``model`` are the values sent, ``None`` for one not sent; the usable
        handle is its ``name``, and its ``session_id`` is the conversation the session is bound to —
        the ``resume`` id when one was given, else empty until the first turn mints one."""
        request = HeadlessCreateRequest(
            cwd=cwd,
            resume=resume,
            agent=agent,
            model=model,
            reasoning_effort=reasoning_effort,
            env=env_vars,
            sandbox=sandbox,
            sandbox_writable_dirs=sandbox_writable_dirs,
            sandbox_read_only_cwd=sandbox_read_only_cwd,
            disable_fleet_admin=disable_fleet_admin,
        )
        body = (
            request.model_dump(by_alias=True, exclude_none=True)
            if request != HeadlessCreateRequest()
            else None
        )
        resp = await self._request("POST", f"/environments/{env_id}/sessions/headless", json=body)
        return StatusSnapshot.model_validate(resp.json())

    async def get_session_status(
        self, env_id: str, name: str, wait_ms: int | None
    ) -> StatusSnapshot:
        """Get the unified status snapshot for either kind (surface ① ``GET .../sessions/{name}``).
        The optional ``wait_ms`` wake-on-idle rides as ``?waitMs=`` (worker-capped at 10s); absent ⇒
        return immediately. ``StatusSnapshot.status`` is the fine ``HeadlessStatus`` for a headless
        session and ``None`` for an interactive one (the tool layer derives a coarse status
        there)."""
        params = {"waitMs": wait_ms} if wait_ms is not None else None
        resp = await self._request("GET", f"/environments/{env_id}/sessions/{name}", params=params)
        return StatusSnapshot.model_validate(resp.json())

    async def end_session(self, env_id: str, name: str) -> None:
        """End a session, either kind (surface ① ``DELETE .../sessions/{name}``). Idempotent — a
        ``204`` even for an already-gone session; an unknown env still raises the ① 404."""
        await self._request("DELETE", f"/environments/{env_id}/sessions/{name}")

    # --- headless drive ----------------------------------------------------------------

    async def send_session_message(self, env_id: str, name: str, text: str, mid_turn: bool) -> None:
        """Send a message to a headless session (surface ①
        ``POST .../sessions/headless/{name}/messages``), ``202``. An ``idle`` or ``error`` session
        flips ``busy`` synchronously, starting a turn. A ``busy`` one takes the message into its
        turn in flight only with ``mid_turn``, and then only until that turn is ending or being
        interrupted. Every other send is the distinct ``409 session-busy`` — it raises a
        :class:`ControllerError` whose ``problem.type`` is ``session-busy`` (NOT conflated with the
        env-not-running ``409 conflict``)."""
        body = HeadlessSendRequest(message=text, mid_turn=mid_turn).model_dump(by_alias=True)
        await self._request(
            "POST", f"/environments/{env_id}/sessions/headless/{name}/messages", json=body
        )

    async def get_session_log(
        self, env_id: str, name: str, head: int | None, tail: int | None
    ) -> SessionLogResponse:
        """Read the condensed session log (surface ① ``GET .../sessions/headless/{name}/log``).
        ``head`` / ``tail`` are line counts (``?head=N`` / ``?tail=N``); absent ⇒ all lines.
        **Condensed lines only** — there is no raw-JSON option (CT-15)."""
        params: dict[str, int] = {}
        if head is not None:
            params["head"] = head
        if tail is not None:
            params["tail"] = tail
        resp = await self._request(
            "GET", f"/environments/{env_id}/sessions/headless/{name}/log", params=params or None
        )
        return SessionLogResponse.model_validate(resp.json())

    async def interrupt_session(self, env_id: str, name: str) -> None:
        """Interrupt the in-flight turn (surface ① ``POST .../sessions/headless/{name}/interrupt``).
        ``204``; the session stays alive and the current message resolves ``interrupted``."""
        await self._request("POST", f"/environments/{env_id}/sessions/headless/{name}/interrupt")

    async def stream_session_response(
        self, env_id: str, name: str, wait_ms: int | None, offset: int | None
    ) -> ResponseRead:
        """Consume the headless response SSE to a single outcome (surface ①
        ``GET .../sessions/headless/{name}/response``). Forwards a **large** ``waitMs`` (+ optional
        ``offset``) so one call holds the stream open for the whole turn, then reads ``event: log``
        (LogEvent) — skipped, ``get_session_log`` is the forensic path — and ``event: message``
        (MessageEvent) — collected — through to the terminal ``event: result`` (ResultEvent). If
        the bounded ``waitMs`` expires first the worker emits a non-terminal ``event: incomplete``
        → no result (the tool maps that to ``state: running`` for the caller to re-poll); a stream
        that ends without a terminal frame likewise. ``: keepalive`` comment heartbeats are
        ignored.

        MUST ride the DEDICATED streaming client (``RESPONSE_STREAM_TIMEOUT``, read > the 20s worker
        heartbeat) — the default 15s buffered client would kill a quiet-but-alive turn between
        heartbeats. A non-200 upstream (worker ``404`` / ``409 session-busy`` / …) is read and
        raised as a :class:`ControllerError` before any frame, exactly like the buffered methods."""
        params: dict[str, object] = {}
        if wait_ms is not None:
            params["waitMs"] = wait_ms
        if offset is not None:
            params["offset"] = offset
        url = f"{self._base}/environments/{env_id}/sessions/headless/{name}/response"
        headers = {**self._headers(), "Accept": "text/event-stream"}
        try:
            async with self._client.stream(
                "GET", url, params=params or None, headers=headers
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise self._error(resp)
                return await self._consume_response_sse(resp)
        except httpx.RequestError as exc:
            raise self._transport_error() from exc

    @staticmethod
    async def _consume_response_sse(resp: httpx.Response) -> ResponseRead:
        """Parse the worker's SSE frames to a single outcome: the ``message`` frames, and the
        terminal :class:`ResultEvent` — none on a non-terminal ``incomplete`` frame or a stream
        that ends with no terminal frame. A ``message`` frame does not end the read. ``log``
        frames are skipped and ``: keepalive`` comment lines ignored.

        Lines split on LF alone: the worker's JSON writes U+0085 raw, which ``aiter_lines``
        (``str.splitlines`` semantics) would take for a line end."""
        messages: list[MessageEvent] = []
        event_type: str | None = None
        data = ""
        pending = b""
        async for chunk in resp.aiter_bytes():
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for raw in lines:
                line = raw.decode("utf-8").removesuffix("\r")
                if line == "":  # blank line terminates one SSE frame — dispatch it
                    if event_type == "result":
                        return ResponseRead(tuple(messages), ResultEvent.model_validate_json(data))
                    if event_type == "incomplete":
                        return ResponseRead(tuple(messages), None)
                    if event_type == "message":
                        messages.append(MessageEvent.model_validate_json(data))
                    event_type = None
                    data = ""
                    continue
                if line.startswith(":"):
                    continue  # an SSE comment (the `: keepalive` heartbeat)
                if line.startswith("event:"):
                    event_type = line[len("event:") :].strip()
                elif line.startswith("data:"):
                    data = line[len("data:") :].removeprefix(" ")
        return ResponseRead(tuple(messages), None)
