"""FastAPI application factory for the controller REST API (surface ①).

Phase 3a wires the read surface — environments (list/get), repo discovery, profiles,
capacity, health — against a :class:`~kubecoder_controller.context.ControllerContext`.
``/healthz`` and ``/readyz`` are unauthenticated (k8s probes); every other route requires
the surface ① bearer token. The mutating endpoints (create/stop/start/delete + the tunnel
proxy) land in 3b.

The sync ``kubernetes`` client and the disk reads are blocking, so they run off the event
loop via ``anyio.to_thread`` (the controller is otherwise async FastAPI + uvicorn).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import Depends, FastAPI, Query, Response

from kubecoder_contracts import (
    CapacityView,
    CodeTunnelProfile,
    CreateEnvironmentRequest,
    Environment,
    EnvStatus,
    ListResponse,
    ProblemType,
    ProfileItem,
    RepoSort,
    SessionListResponse,
    SessionOpResult,
    SyncRequest,
    SyncResult,
    TunnelStatus,
)

from .auth import make_token_dependency
from .config import profile_memory_limit
from .context import ControllerContext
from .errors import ProblemException, problem_exception_handler
from .repos import GithubUnavailable

# A module-level singleton default so a truly body-less ``POST .../sync`` resolves to a
# safe-sync without a 422 — FastAPI treats a single Pydantic body param as required unless it
# carries a default *value* (B008 forbids constructing it inline in the signature).
_DEFAULT_SYNC_REQUEST = SyncRequest()


def create_app(context: ControllerContext) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Start the event emitter before the watch, so the baseline/transitions can emit.
        if context.emitter is not None:
            context.emitter.start()
        # Warm the env cache + start the watch threads (blocking k8s list → off-thread).
        await anyio.to_thread.run_sync(context.watch.start)
        # The cache is now warm, so a stuck bring-up (objects applied, no pod, no error) reads
        # pod-less correctly: run the one-shot recovery kick (disk + cache → off-thread) before
        # the periodic loop takes over (slice 023, D3). It MUST run after watch.start() so a
        # pre-warm pass can't mass-error healthy running envs.
        await anyio.to_thread.run_sync(context.recovery.recover_stuck)
        context.recovery_loop.start()
        # The cache is now warm, so the running set is derivable: dial every already-running env.
        if context.notifications is not None:
            await context.notifications.start()
        try:
            yield
        finally:
            context.watch.stop()
            context.recovery_loop.stop()
            if context.notifications is not None:
                await context.notifications.stop()
            if context.emitter is not None:
                context.emitter.stop()
            if context.executor is not None:
                context.executor.shutdown(wait=False)
            for client in (
                context.http_client,
                context.worker_http_client,
                context.notifications_http_client,
            ):
                if client is not None:
                    await client.aclose()

    app = FastAPI(title="KubeCoder controller", lifespan=lifespan)
    app.add_exception_handler(ProblemException, problem_exception_handler)
    require_token = make_token_dependency(context.settings.api_token)
    auth = [Depends(require_token)]

    # --- health ------------------------------------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, object]:
        ready, checks = context.readiness()
        if not ready:
            response.status_code = 503
        return {"status": "ok" if ready else "not-ready", "checks": checks}

    # --- environments ------------------------------------------------------------------

    @app.get("/environments", response_model=ListResponse[Environment], dependencies=auth)
    async def list_environments(
        status: EnvStatus | None = None, repo: str | None = None
    ) -> ListResponse[Environment]:
        items = await anyio.to_thread.run_sync(lambda: context.store.list(status, repo))
        return ListResponse[Environment](items=items)

    @app.get("/environments/{env_id}", response_model=Environment, dependencies=auth)
    async def get_environment(env_id: str) -> Environment:
        env = await anyio.to_thread.run_sync(context.store.get, env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        return env

    @app.post("/environments", response_model=Environment, status_code=202, dependencies=auth)
    async def create_environment(
        body: CreateEnvironmentRequest, response: Response
    ) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.create, body.repo)
        response.headers["Location"] = f"/environments/{env.env_id}"
        return env

    @app.post("/environments/{env_id}/stop", response_model=Environment, dependencies=auth)
    async def stop_environment(env_id: str, response: Response) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.stop, env_id)
        response.status_code = 200 if env.status == EnvStatus.stopped else 202
        return env

    @app.post("/environments/{env_id}/start", response_model=Environment, dependencies=auth)
    async def start_environment(env_id: str, response: Response) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.start, env_id)
        response.status_code = 200 if env.status == EnvStatus.running else 202
        return env

    @app.delete(
        "/environments/{env_id}", response_model=Environment, status_code=202, dependencies=auth
    )
    async def delete_environment(env_id: str) -> Environment:
        return await anyio.to_thread.run_sync(context.env_service.delete, env_id)

    @app.post("/environments/{env_id}/sync", response_model=SyncResult, dependencies=auth)
    async def sync_environment(
        env_id: str, body: SyncRequest = _DEFAULT_SYNC_REQUEST
    ) -> SyncResult:
        # The whole orchestration is blocking (git + disk + k8s), so it runs off the loop.
        return await anyio.to_thread.run_sync(context.sync_service.sync, env_id, body.mode)

    # --- code-tunnel (per-env proxy to the worker) -------------------------------------

    @app.post(
        "/environments/{env_id}/tunnel", response_model=TunnelStatus, dependencies=auth
    )
    async def start_tunnel(env_id: str) -> TunnelStatus:
        return await context.tunnel_service.start(env_id)

    @app.get("/environments/{env_id}/tunnel", response_model=TunnelStatus, dependencies=auth)
    async def tunnel_status(env_id: str) -> TunnelStatus:
        return await context.tunnel_service.status(env_id)

    @app.delete("/environments/{env_id}/tunnel", status_code=204, dependencies=auth)
    async def stop_tunnel(env_id: str) -> Response:
        await context.tunnel_service.stop(env_id)
        return Response(status_code=204)

    # --- sessions (per-env proxy to the worker) ----------------------------------------

    @app.get(
        "/environments/{env_id}/sessions",
        response_model=SessionListResponse,
        dependencies=auth,
    )
    async def list_sessions(env_id: str) -> SessionListResponse:
        return await context.session_service.list(env_id)

    @app.post(
        "/environments/{env_id}/sessions",
        response_model=SessionOpResult,
        dependencies=auth,
    )
    async def start_session(env_id: str) -> SessionOpResult:
        return await context.session_service.start(env_id)

    @app.delete(
        "/environments/{env_id}/sessions/{name}", status_code=204, dependencies=auth
    )
    async def stop_session(env_id: str, name: str) -> Response:
        await context.session_service.stop(env_id, name)
        return Response(status_code=204)

    @app.post(
        "/environments/{env_id}/sessions/{name}/clear",
        response_model=SessionOpResult,
        dependencies=auth,
    )
    async def clear_session(env_id: str, name: str) -> SessionOpResult:
        return await context.session_service.clear(env_id, name)

    # --- repos -------------------------------------------------------------------------

    @app.get("/repos", dependencies=auth)
    async def list_repos(
        q: str | None = None,
        sort: RepoSort = RepoSort.name,
        page: int = Query(1, ge=1),
        per_page: int = Query(50, ge=1, le=200, alias="perPage"),
    ) -> ListResponse:
        try:
            if q is not None:
                return ListResponse(items=await context.repo_service.search(q))
            return ListResponse(items=await context.repo_service.list(sort, page, per_page))
        except GithubUnavailable as exc:
            raise ProblemException(
                502, ProblemType.worker_unreachable, "GitHub is unreachable", detail=str(exc)
            ) from exc

    @app.get("/repos/recent", dependencies=auth)
    async def recent_repos() -> ListResponse:
        items = await anyio.to_thread.run_sync(context.repo_service.recents)
        return ListResponse(items=items)

    # --- profiles & capacity -----------------------------------------------------------

    @app.get("/profiles", response_model=ListResponse[ProfileItem], dependencies=auth)
    def list_profiles() -> ListResponse[ProfileItem]:
        items = [
            ProfileItem(
                name=name,
                capabilities=profile.capabilities,
                default_memory_limit=profile_memory_limit(profile),
                code_tunnel=CodeTunnelProfile(auto_start=profile.code_tunnel.auto_start),
            )
            for name, profile in context.config.profiles.items()
        ]
        return ListResponse[ProfileItem](items=items)

    @app.get("/capacity", response_model=CapacityView, dependencies=auth)
    async def capacity() -> CapacityView:
        return await anyio.to_thread.run_sync(context.capacity.capacity)

    return app
