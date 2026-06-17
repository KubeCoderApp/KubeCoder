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
    Environment,
    EnvStatus,
    ListResponse,
    ProblemType,
    ProfileItem,
    RepoSort,
)

from .auth import make_token_dependency
from .config import profile_memory_limit
from .context import ControllerContext
from .errors import ProblemException, problem_exception_handler
from .repos import GithubUnavailable


def create_app(context: ControllerContext) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Warm the env cache + start the watch threads (blocking k8s list → off-thread).
        await anyio.to_thread.run_sync(context.watch.start)
        try:
            yield
        finally:
            context.watch.stop()
            if context.http_client is not None:
                await context.http_client.aclose()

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
