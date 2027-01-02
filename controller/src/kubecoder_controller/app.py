"""FastAPI application factory for the controller REST API (surface ①).

Every route is declared here against a :class:`~kubecoder_controller.context.ControllerContext` —
the environment reads and mutations, repo discovery, profiles, capacity, the tunnel proxy, the
editor-token proxy, the client-credential lifecycle, the catalog and the health probes.

This module declares ten unauthenticated routes — the two k8s probes (``/healthz``,
``/readyz``), the three browser-followed redirects (``/environments/{env_id}/tunnel/open`` and
``/environments/{env_id}/ssh/open``, D089; ``/logs/{env_id}``, D171), the in-pod-facing catalog
read (``/catalog``, D182), KubeCoder's own address (``/address``), its root certificate
(``/ca.crt``), and the two client-enrollment routes a machine holding no credential has no bearer
to call anything else with (``POST /clients/enrollments`` and
``GET /clients/enrollments/{request_id}``, 187 — neither mints, an operator approves every
credential); every other route declared here requires the surface ① bearer token. This list is the
one enumeration of the open set in this module: the routes themselves point back at it rather than
each naming the others.
FastAPI additionally serves ``/openapi.json``, ``/docs`` and ``/redoc`` without a bearer (not
overridden below) — see ``controller/docs/architecture/auth.md`` for the full open surface.

The sync ``kubernetes`` client and the disk reads are blocking, so they run off the event
loop via ``anyio.to_thread`` (the controller is otherwise async FastAPI + uvicorn).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import anyio.to_thread
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, StreamingResponse

from kubecoder_contracts import (
    CONTENT_SHA256_HEADER,
    ENV_WAIT_OUTCOME_HEADER,
    CapacityView,
    CatalogPortView,
    CatalogServiceView,
    CatalogToolchainView,
    CatalogView,
    CheckManifestRequest,
    ClientEnrollmentStatus,
    ClientEnrollmentTicket,
    ClientItem,
    ClientSource,
    ControllerAddress,
    CreateEnvironmentRequest,
    CreateEnvironmentTimerRequest,
    CreatePromptRunRequest,
    CreateTimerRequest,
    EditorToken,
    EnrollClientRequest,
    Environment,
    EnvironmentListResponse,
    EnvStatus,
    EnvWait,
    FileFindResult,
    FileListing,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    ImageDrift,
    ListResponse,
    MintClientCredentialRequest,
    MintedClientCredential,
    ProblemType,
    ProfileItem,
    ProjectCommandRequest,
    ProjectCommandResult,
    ProjectListResponse,
    PromptRunAccepted,
    RenameEnvironmentRequest,
    RepoCleanupResult,
    RepoSort,
    SessionCwdsResponse,
    SessionListResponse,
    SessionLogResponse,
    SessionOpResult,
    SessionStartRequest,
    StatusSnapshot,
    Timer,
    TimerLog,
    TimerLogRecord,
    TunnelStatus,
    UsageReading,
)

from .auth import (
    SELF_ACTION_CHECK,
    SELF_ACTION_READ,
    SELF_ACTION_RENAME,
    SELF_ACTION_RESTART,
    SELF_ACTION_STOP,
    SELF_ACTION_TIMERS,
    ClientPrincipal,
    current_principal,
    make_self_action_guard,
    normalize_client_name,
)
from .certificate_authority import CertificateAuthorityError
from .client_credentials import (
    ClientCredentialStoreUnreadable,
    ClientNameRefused,
    validate_client_name,
)
from .client_enrollment import EnrollmentCapacityReached
from .config import profile_memory_limit, sidecar_memory_limit
from .context import ControllerContext
from .env_wait import DEFAULT_WAIT_MS
from .errors import (
    ProblemException,
    problem_exception_handler,
    request_validation_exception_handler,
    unhandled_exception_handler,
    unknown_env_problem,
)
from .file_service import (
    FIND_DEFAULT_LIMIT,
    FIND_MAX_LIMIT,
    LIST_DEFAULT_LIMIT,
    LIST_MAX_LIMIT,
    MAX_FILE_BYTES,
)
from .podcomposer import (
    WORK_MOUNT_PATH,
    CatalogUnavailable,
    SecretCatalog,
    required_catalog_keys,
)
from .repos import GithubUnavailable
from .sessions import ResponseFormat

logger = logging.getLogger(__name__)


async def _run_upgrade_roll(context: ControllerContext) -> None:
    """The boot upgrade roll (083, D156), off the event loop and off the startup path.

    A pass-level failure is contained here rather than raised: the task is awaited only by the
    lifespan's teardown, and an exception carried that far would break shutdown for a pass that is
    on nobody's critical path once the socket is open. Contained is not silent — the roll's own
    per-env containment already logs each env, and this backstop logs the pass."""
    try:
        await anyio.to_thread.run_sync(context.upgrade_roll.roll)
    except Exception:  # noqa: BLE001 — the backstop: a failed pass must not break shutdown
        logger.exception(
            "the boot upgrade roll failed; envs may still run a stale worker or an old secret"
        )


async def _unprojectable_problem(context: ControllerContext, env_id: str) -> ProblemException:
    """The refusal for an env the store would not project — ``store.get`` answered ``None``.

    That ``None`` conflates an env with no record and one whose record is on the share but whose
    read faulted; ``store.has_record`` is the discriminator. Answering "no such env" to the second
    invites a client to bury a live env, so it is a retryable ``503`` instead. Shared by the two
    ``read`` routes on the env resource — the single-env GET and its state stream, whose connect
    snapshot comes from the same ``store.get``."""
    has_record = await anyio.to_thread.run_sync(context.store.has_record, env_id)
    return unknown_env_problem(env_id, has_record=has_record)


def create_app(context: ControllerContext) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 251 — the usage poll touches no environment, so its first poll runs at once rather than
        # behind the warm or the boot upgrade roll.
        context.usage.start()
        # Warm the env cache + start the watch threads (blocking k8s list → off-thread).
        await anyio.to_thread.run_sync(context.watch.start)
        # 105 — the tunnel-reservation reaper: a one-shot startup kick (R2 delayed delete + the
        # orphan sweep over the persisted code_tunnel.json ledger) then the periodic daemon,
        # mirroring the stuck-env pass. It runs BEFORE the stuck-env kick on purpose: that pass's
        # orphan-FOLDER sweep removes a metadata-less env remnant past its grace, and a
        # reservation file inside such a remnant must be reclaimed before that removal deletes
        # the only copy of its tunnel identity. Disk-only, so it needs nothing warmed.
        await anyio.to_thread.run_sync(context.tunnel_reservations.run_reaper_pass)
        context.tunnel_reservation_loop.start()
        # The cache is now warm, so a stuck bring-up (objects applied, no pod, no error) reads
        # pod-less correctly: run the one-shot stuck-env kick (disk + cache → off-thread) before
        # the periodic loop takes over (slice 023, D3). It MUST run after watch.start() so a
        # pre-warm pass can't mass-error healthy running envs.
        await anyio.to_thread.run_sync(context.stuck_env.run_pass)
        # 190 — arm the departure detector, and only HERE. Until this call it takes no verdict at
        # all: the watch threads started above open with a list-and-watch that re-delivers every
        # surviving object as a synthetic ADDED, and a departure recorded off that burst latches an
        # error that makes the pass above decline the bring-back forever (departure.py, gate 0).
        # After the pass RETURNS, not before it or during it: the bring-back is what disarms the
        # detector honestly (its start's ``set_op`` clears the pod-alive marker), so closing the
        # window any earlier would re-open the race for the envs the pass had not yet reached.
        context.departure.close_boot_window()
        # 240 — stop every env whose pod carries a timer overflow lease: no run survives a restart,
        # so each lease has lost its run (ruling D1). After the warm (it reads leases off the cache)
        # and BEFORE the roll is spawned below, which must never restart a leased env. Awaited: it
        # costs one pod delete per leased env.
        await anyio.to_thread.run_sync(context.upgrade_roll.stop_leased)
        context.stuck_env_loop.start()
        # The cache is now warm, so the running set is derivable: dial every already-running env.
        if context.notifications is not None:
            await context.notifications.start()
        # 170 — the SSH host-identity renewal tick. It runs AFTER the subscribers: its pass walks
        # the worker-status cache, which only they fill, so a pass before them would find nothing.
        # An asyncio task rather than a daemon thread — its pass ends in a surface-③ call on the
        # shared async worker client (ssh_identity.py). Pod-start pushes do not wait for it; the
        # subscriber's /status re-pull carries those.
        context.ssh_identity_loop.start()
        # The HTTPS certificates' tick, here for the same reasons.
        context.https_certificate_loop.start()
        # 083 — the boot upgrade roll (D156): restart every env whose live pod was composed by an
        # older deployment, so no env pod runs a stale worker against a newer controller, or
        # started with another value of a secret than the cluster holds now. It is the one startup
        # pass whose cost is O(fleet), and uvicorn creates the listening socket only after this
        # startup half RETURNS — so awaiting it here would hold :8080 CLOSED for the whole roll,
        # giving every probe a connection-refused rather than a 503. It is therefore spawned, not
        # awaited, and spawned LAST: nothing is awaited after this line, so the pass cannot start
        # until the lifespan has handed control back and the socket is open.
        #
        # Its two correctness predecessors are what fix that position (the pass itself is blocking
        # k8s + disk, so it runs off-thread like its neighbours):
        #   - AFTER watch.start() — mandatory. The pass reads pod state from the live cache; run
        #     before the warm and every env reads pod-less, so it would silently roll NOTHING — a
        #     missed roll, the exact hole slice 083 closes. (Same guard as the stuck-env kick
        #     above.)
        #   - AFTER the stuck-env kick — so that pass judges "stuck" against the PRE-roll world (the
        #     roll refreshes op_set_at via set_op).
        # Its position relative to notifications.start() carries nothing: the subscriber set
        # converges through on_env_changed. The open socket does reach the pass, though — a mutating
        # surface-① op can take an env's job slot ahead of the walk, and gate 3 then skips that env
        # (loudly, if it is behind) rather than fighting the job.
        roll = asyncio.create_task(_run_upgrade_roll(context))
        # 227 — the timer loop ticks only once the roll above has finished: the roll restarts
        # running envs, and a run started under it would lose its pod mid-turn. Starting it awaits
        # nothing.
        context.timer_loop.start(after=roll)
        try:
            yield
        finally:
            # Join the background roll before ANY teardown step: its stop/start ops drive the
            # executor, which the lines below shut down.
            await roll
            context.watch.stop()
            context.stuck_env_loop.stop()
            context.tunnel_reservation_loop.stop()
            # Ahead of the clients below: a timer run and a standalone run drive the worker clients
            # this teardown closes, and a standalone run's webhook delivery the webhook client.
            await context.timer_loop.stop()
            await context.standalone_runs.stop()
            # Ahead of the notification subscribers and the clients below: an in-flight pass holds
            # the worker client this teardown goes on to close.
            await context.ssh_identity_loop.stop()
            await context.https_certificate_loop.stop()
            if context.notifications is not None:
                await context.notifications.stop()
            if context.executor is not None:
                context.executor.shutdown(wait=False)
            await context.usage.stop()
            for client in (
                context.http_client,
                context.worker_http_client,
                context.sessions_stream_http_client,
                context.notifications_http_client,
                context.webhook_http_client,
                context.project_worker_http_client,
                context.usage_http_client,
            ):
                if client is not None:
                    await client.aclose()
            if context.tunnel_reclaim_client is not None:
                context.tunnel_reclaim_client.close()  # sync httpx — no await
            if context.image_digests is not None:
                context.image_digests.close()  # sync httpx — no await

    app = FastAPI(title="KubeCoder controller", lifespan=lifespan)
    app.add_exception_handler(ProblemException, problem_exception_handler)
    # Override FastAPI's default RequestValidationError handler so a pydantic body/query/path
    # failure returns problem+json (type=validation-error) with a top-level `errors` extension,
    # matching surface ①'s error contract instead of the default `{"detail": [...]}` shape.
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    # The backstop: anything the two handlers above do not map would otherwise reach Starlette's
    # default and leave as plain-text `Internal Server Error`, breaking every client's problem+json
    # decode. It renders through the same handler as the other two, so an unmapped failure is
    # byte-shaped like a mapped one.
    app.add_exception_handler(Exception, unhandled_exception_handler)
    # Surface ① resolves a bearer to a principal and authorizes per route (D102): a named client's
    # opaque credential resolves to an unrestricted client principal; a per-env self-action token is
    # authorized only on its own env's whitelisted self-action. Every guarded route is operator-only
    # except those declaring a whitelisted self-action; the guard reads {env_id} from
    # request.path_params (None on env-less routes).
    guard = make_self_action_guard(context)
    operator_only = [Depends(guard(None))]
    restart_auth = [Depends(guard(SELF_ACTION_RESTART))]
    stop_auth = [Depends(guard(SELF_ACTION_STOP))]
    rename_auth = [Depends(guard(SELF_ACTION_RENAME))]
    read_auth = [Depends(guard(SELF_ACTION_READ))]
    timers_auth = [Depends(guard(SELF_ACTION_TIMERS))]
    check_auth = [Depends(guard(SELF_ACTION_CHECK))]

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
    # `wait=ready|settled` + `waitMs` (slice 216) hold the response until the env is there, so a
    # caller stops watching pod readiness from outside the API; absent it every route below answers
    # exactly as it did before, because an operator starting an env by hand does not expect the call
    # to sit there. The four OP routes wait `anchored`: the predicate is satisfied only by state
    # from the bring-up that call scheduled, never by the pre-call snapshot — which on `restart`
    # reads `running` with `setupRunning` false while the old pod is merely terminating. `get`
    # scheduled nothing and reads the predicate directly (env_wait.py). The status-code rules are
    # unchanged; they simply read the post-wait snapshot.

    @app.get("/environments", response_model=EnvironmentListResponse, dependencies=operator_only)
    async def list_environments(
        status: EnvStatus | None = None,
        repo: str | None = None,
        managed_by: str | None = Query(None, alias="managedBy"),
    ) -> EnvironmentListResponse:
        # Not the shared `ListResponse` envelope: this route also names the envs it could not
        # project, so a client diffing what it holds against `items` does not read a read fault as
        # a departure. The other four list routes carry no such class.
        manager = None if managed_by is None else normalize_client_name(managed_by)
        listing = await anyio.to_thread.run_sync(
            lambda: context.store.list(status, repo, managed_by=manager)
        )
        return EnvironmentListResponse(items=listing.items, unprojectable=listing.unprojectable)

    @app.get("/environments/{env_id}", response_model=Environment, dependencies=read_auth)
    async def get_environment(
        env_id: str,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = Query(DEFAULT_WAIT_MS, alias="waitMs", ge=0),
    ) -> Environment:
        # `read` is on the self-action whitelist (D184), so an env principal may self-read its OWN
        # env; a named client stays unrestricted and a cross-env/absent token is refused by the
        # guard before this runs.
        env = await anyio.to_thread.run_sync(context.store.get, env_id)
        if env is None:
            # The same discrimination the fleet list makes: `404` is an env with no record, and a
            # record still on the share whose read faulted is a retryable server fault instead.
            raise await _unprojectable_problem(context, env_id)
        return (await context.env_waiter.hold(env_id, env, wait, wait_ms, anchored=False)).env

    @app.get("/environments/{env_id}/state", dependencies=read_auth)
    async def stream_environment_state(env_id: str) -> StreamingResponse:
        # 164 — the pushed env state: the whole `Environment` as an SSE frame on connect and again
        # on every change, so an in-pod client holds one connection instead of re-reading. Same
        # resource and same `read` self-action as `GET /environments/{env_id}` above; the frames
        # come from the reconciler's chokepoint via the hub, so this route observes nothing itself.
        frames = await context.env_state_hub.open(env_id)
        if frames is None:
            # The hub's connect snapshot is `store.get`, so its `None` carries both classes: the
            # route discriminates them exactly as `GET /environments/{env_id}` does, before a byte
            # of the stream is written.
            raise await _unprojectable_problem(context, env_id)
        return StreamingResponse(frames, media_type="text/event-stream")

    @app.get(
        "/environments/{env_id}/image-drift", response_model=ImageDrift, dependencies=read_auth
    )
    async def get_image_drift(env_id: str) -> ImageDrift:
        # Which of the live pod's digest-composed images are older than their tag resolves to
        # now; `kc env describe` warns from it. A read of the same env, so the same
        # `read` self-action as the self-read. The registry is asked on every call, under the
        # bring-up's lookup budget; nothing is cached.
        env = await anyio.to_thread.run_sync(context.store.get, env_id)
        if env is None:
            raise await _unprojectable_problem(context, env_id)
        pod = context.cache.get_pod(env_id)
        resolver = context.image_digests
        if pod is None or resolver is None:
            return ImageDrift()
        return await anyio.to_thread.run_sync(resolver.drift, pod.pinned_images)

    @app.get("/stream", dependencies=operator_only)
    async def stream_fleet_state(
        principal: Annotated[ClientPrincipal, Depends(current_principal)],
    ) -> StreamingResponse:
        # 182 — the fleet-wide client stream: one subscription carrying the controller's projection
        # of EVERY env, as an `event: state` frame per change and an `event: gone` frame per
        # departure. It opens carrying no env snapshot — the client's own `GET /environments` is its
        # reconcile — so unlike the per-env stream there is no snapshot to pick and no 404 arm. The
        # frames come from the reconciler's chokepoint via the hub, so this route observes nothing
        # itself. Operator-only: an env-scoped principal has no business reading the whole fleet,
        # and the guard refused one before this ran — so the principal here is always the named
        # client whose notification cursor the hub keys by.
        frames = await context.fleet_stream_hub.open(principal.name)
        return StreamingResponse(frames, media_type="text/event-stream")

    @app.get("/usage", response_model=UsageReading, dependencies=operator_only)
    async def get_usage() -> UsageReading:
        # 251 — the Claude subscription's usage as the poll last read it. Only the poll calls the
        # endpoint; this route never does. Operator-only, as the fleet stream: any named client.
        return context.usage.reading

    async def hold_op(
        response: Response, env_id: str, env: Environment, wait: EnvWait, wait_ms: int
    ) -> Environment:
        # The four op routes' anchored hold. A held call also says whether its wait was answered,
        # which the snapshot cannot: an expired restart's reads `running` or `stopped`.
        held = await context.env_waiter.hold(env_id, env, wait, wait_ms, anchored=True)
        if held.outcome is not None:
            response.headers[ENV_WAIT_OUTCOME_HEADER] = held.outcome.value
        return held.env

    @app.post(
        "/environments",
        response_model=Environment,
        status_code=202,
        dependencies=operator_only,
    )
    async def create_environment(
        body: CreateEnvironmentRequest,
        principal: Annotated[ClientPrincipal, Depends(current_principal)],
        response: Response,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = Query(DEFAULT_WAIT_MS, alias="waitMs", ge=0),
    ) -> Environment:
        # The manager is the client this call authenticated as, never a body field (slice 250): the
        # operator-only guard refused every env principal before this ran.
        managed_by = principal.name if body.managed else None
        env = await anyio.to_thread.run_sync(
            lambda: context.env_service.create(body.repo, managed_by=managed_by, name=body.name)
        )
        response.headers["Location"] = f"/environments/{env.env_id}"
        return await hold_op(response, env.env_id, env, wait, wait_ms)

    @app.post("/environments/{env_id}/stop", response_model=Environment, dependencies=stop_auth)
    async def stop_environment(env_id: str, response: Response) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.stop, env_id)
        response.status_code = 200 if env.status == EnvStatus.stopped else 202
        return env

    @app.post("/environments/{env_id}/kill", response_model=Environment, dependencies=operator_only)
    async def kill_environment(env_id: str, response: Response) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.kill, env_id)
        response.status_code = 200 if env.status == EnvStatus.stopped else 202
        return env

    @app.post(
        "/environments/{env_id}/start", response_model=Environment, dependencies=operator_only
    )
    async def start_environment(
        env_id: str,
        response: Response,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = Query(DEFAULT_WAIT_MS, alias="waitMs", ge=0),
    ) -> Environment:
        env = await anyio.to_thread.run_sync(context.env_service.start, env_id)
        env = await hold_op(response, env_id, env, wait, wait_ms)
        response.status_code = 200 if env.status == EnvStatus.running else 202
        return env

    @app.delete(
        "/environments/{env_id}",
        response_model=Environment,
        status_code=202,
        dependencies=operator_only,
    )
    async def delete_environment(env_id: str) -> Environment:
        return await anyio.to_thread.run_sync(context.env_service.delete, env_id)

    @app.post(
        "/environments/{env_id}/reset",
        response_model=Environment,
        status_code=202,
        dependencies=operator_only,
    )
    async def reset_environment(
        env_id: str,
        response: Response,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = Query(DEFAULT_WAIT_MS, alias="waitMs", ge=0),
    ) -> Environment:
        # Reset always schedules an async bring-up against a wiped env folder, so it answers a fixed
        # 202 (like create/delete). The blocking validation + submit run off the loop.
        env = await anyio.to_thread.run_sync(context.env_service.reset, env_id)
        return await hold_op(response, env_id, env, wait, wait_ms)

    @app.post(
        "/environments/{env_id}/restart",
        response_model=Environment,
        status_code=202,
        dependencies=restart_auth,
    )
    async def restart_environment(
        env_id: str,
        response: Response,
        wait: EnvWait = EnvWait.none,
        wait_ms: int = Query(DEFAULT_WAIT_MS, alias="waitMs", ge=0),
    ) -> Environment:
        # Body-less: there is no mode to choose. Always 202 — restart validates, then always
        # schedules a bring-up, so it never has stop's already-there 200 to answer. The validation +
        # the stop are blocking (disk + k8s), so the whole thing runs off the loop.
        env = await anyio.to_thread.run_sync(context.env_service.restart, env_id)
        return await hold_op(response, env_id, env, wait, wait_ms)

    @app.post("/environments/{env_id}/manifest-check", status_code=204, dependencies=check_auth)
    async def check_manifest(env_id: str, body: CheckManifestRequest) -> Response:
        # 253 — restart's composition check on a manifest the caller sends, for the repo it names.
        # It goes through the seam restart validates with, so the two give one answer, and it
        # reads nothing off the env's checkout and writes nothing. The catalog read is blocking
        # (k8s), so it runs off the loop.
        await anyio.to_thread.run_sync(
            context.env_service.check_manifest, env_id, body.repo, body.manifest
        )
        return Response(status_code=204)

    @app.post(
        "/environments/{env_id}/repos/cleanup",
        response_model=RepoCleanupResult,
        dependencies=operator_only,
    )
    async def cleanup_repos(env_id: str) -> RepoCleanupResult:
        # EP-01 (slice 058, bulk since slice 103): re-detect the env's dead-weight repo copies,
        # delete ALL of them and return the updated snapshot with the copies removed. Bodyless —
        # there is nothing to select. Blocking (disk stat + rmtree), so it runs off the event loop.
        return await anyio.to_thread.run_sync(context.repo_cleanup_service.cleanup, env_id)

    @app.post("/environments/{env_id}/rename", response_model=Environment, dependencies=rename_auth)
    async def rename_environment(env_id: str, body: RenameEnvironmentRequest) -> Environment:
        # Validate + persist are blocking (disk + k8s), so they run off the loop; the best-effort
        # live push to a running env's worker is async and awaited here. A push failure does NOT
        # fail the rename — the name is durable in metadata regardless (CT-07), and the reconcile
        # that carries the new name to the pushed state runs inside that off-thread phase, ahead of
        # the push, so a swallowed push still leaves the stream right.
        env = await anyio.to_thread.run_sync(
            context.rename_service.validate_and_persist, env_id, body.name
        )
        await context.rename_service.push(env_id, env.name)
        return env

    # --- env files (slice 245): the env's /work straight off the share, never via the worker --
    # Operator-only: a named client reads and writes any env's files, the in-pod self-action token
    # none. The service resolves the in-pod path and does every disk touch off the event loop.

    @app.get("/environments/{env_id}/file", dependencies=operator_only)
    async def read_file(env_id: str, path: str) -> Response:
        content = await anyio.to_thread.run_sync(context.file_service.read, env_id, path)
        return Response(
            content=content.data,
            media_type="application/octet-stream",
            headers={CONTENT_SHA256_HEADER: content.sha256},
        )

    @app.put("/environments/{env_id}/file", status_code=204, dependencies=operator_only)
    async def write_file(
        env_id: str,
        path: str,
        request: Request,
        expected_sha256: str | None = Query(None, alias="expectedSha256", pattern="^[0-9a-f]{64}$"),
    ) -> Response:
        # Reads one chunk past the cap at most: the service refuses the body as too large.
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FILE_BYTES:
                break
        sha256 = await anyio.to_thread.run_sync(
            context.file_service.write, env_id, path, bytes(body), expected_sha256
        )
        return Response(status_code=204, headers={CONTENT_SHA256_HEADER: sha256})

    @app.delete("/environments/{env_id}/file", status_code=204, dependencies=operator_only)
    async def delete_file(env_id: str, path: str) -> Response:
        await anyio.to_thread.run_sync(context.file_service.delete, env_id, path)
        return Response(status_code=204)

    @app.get("/environments/{env_id}/files", response_model=FileListing, dependencies=operator_only)
    async def list_files(
        env_id: str,
        path: str = WORK_MOUNT_PATH,
        offset: int = Query(0, ge=0),
        limit: int = Query(LIST_DEFAULT_LIMIT, ge=1, le=LIST_MAX_LIMIT),
    ) -> FileListing:
        return await anyio.to_thread.run_sync(
            context.file_service.list_directory, env_id, path, offset, limit
        )

    @app.get(
        "/environments/{env_id}/files/find",
        response_model=FileFindResult,
        dependencies=operator_only,
    )
    async def find_files(
        env_id: str,
        pattern: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(FIND_DEFAULT_LIMIT, ge=1, le=FIND_MAX_LIMIT),
    ) -> FileFindResult:
        return await anyio.to_thread.run_sync(
            context.file_service.find, env_id, pattern, offset, limit
        )

    # --- code-tunnel (per-env proxy to the worker) -------------------------------------

    def _surface_tunnel_url(env_id: str, status: TunnelStatus) -> TunnelStatus:
        # Rewrite the surfaced url to the redirect link (D089) when the worker reports a raw
        # vscode:// deep link; leave it null when there is no raw url, and make it null while
        # KubeCoder has no address to put in a link. model_copy preserves
        # state/verification_uri/user_code/expires_at. The service stays RAW (no-loop, D4) — the
        # rewrite lives only here at the route layer.
        if status.url:
            return status.model_copy(update={"url": context.own_address.tunnel_open_url(env_id)})
        return status

    @app.post(
        "/environments/{env_id}/tunnel", response_model=TunnelStatus, dependencies=operator_only
    )
    async def start_tunnel(env_id: str) -> TunnelStatus:
        return _surface_tunnel_url(env_id, await context.tunnel_service.start(env_id))

    @app.get(
        "/environments/{env_id}/tunnel", response_model=TunnelStatus, dependencies=operator_only
    )
    async def tunnel_status(env_id: str) -> TunnelStatus:
        return _surface_tunnel_url(env_id, await context.tunnel_service.status(env_id))

    @app.delete("/environments/{env_id}/tunnel", status_code=204, dependencies=operator_only)
    async def stop_tunnel(env_id: str) -> Response:
        await context.tunnel_service.stop(env_id)
        return Response(status_code=204)

    @app.get("/environments/{env_id}/tunnel/open")
    async def tunnel_open(env_id: str) -> Response:
        # UNAUTHENTICATED (no auth dependency; the module docstring holds the open set): a
        # tappable link that 307-redirects to the worker's RAW vscode:// deep
        # link (D089). The live path stays RAW (no-loop, D4) — TunnelService.status returns the
        # vscode:// value, so the redirect target is the deep link, never this route. Every
        # non-redirect outcome collapses to a BARE 404 with no body so an unauthenticated caller
        # can't tell unknown / stopped / unreachable / tunnel-less apart (D2 no-leak). Catch
        # ProblemException SPECIFICALLY — a genuine bug still surfaces as 500; never raise
        # ProblemException here (its handler would emit a problem+json body, leaking the
        # controller's error vocabulary).
        try:
            status = await context.tunnel_service.status(env_id)
        except ProblemException:
            # Debug-only (PUBLIC unauthenticated endpoint — scanners will hit it; keep it off
            # info/warning to avoid log spam). Distinguishes a dead-link tap from a broken route
            # without echoing the raw vscode:// value.
            logger.debug("tunnel/open: no active tunnel for env %s", env_id)
            return Response(status_code=404)
        if not status.url:
            logger.debug("tunnel/open: no active tunnel for env %s", env_id)
            return Response(status_code=404)
        return RedirectResponse(url=status.url, status_code=307)

    # --- the web editor's token (per-env proxy to the worker) ---------------------------

    @app.get(
        "/environments/{env_id}/editor/token",
        response_model=EditorToken,
        dependencies=operator_only,
    )
    async def editor_token(env_id: str) -> EditorToken:
        # Operator-only, so the env's own self-action token is refused it (default-deny). The token
        # is read afresh from the worker on every call and rides this body alone.
        return await context.editor_service.token(env_id)

    # --- ssh transport (the Remote-SSH deep-link redirect) ------------------------------

    @app.get("/environments/{env_id}/ssh/open")
    async def ssh_open(env_id: str) -> Response:
        # UNAUTHENTICATED (no auth dependency; the module docstring holds the open set): the
        # operator taps this from a Telegram button, in a browser, which carries no token. 307 to
        # the raw vscode://…/ssh-remote+ubuntu@<host>/… deep link (D089), on the host the env is
        # reached at now. Its source is not the projection: the projected
        # `capabilities.sshd.url` is this very route (no-loop, D4).
        #
        # An unknown, stopped or unreachable env (no worker-status entry), a deployment with sshd
        # disabled (no worker ever reports `running`), an sshd that is down and an env that is
        # reached at nothing all collapse to the same BARE 404 with no body: an unauthenticated
        # caller cannot tell them apart (D2 no-leak), and no problem+json leaks the controller's
        # error vocabulary. Nothing here can raise a ProblemException — the reads are in-memory
        # dict lookups — so unlike tunnel/open there is no catch to write.
        link = context.store.ssh_deep_link(env_id)
        if link is None:
            # Debug-only (PUBLIC unauthenticated endpoint — scanners will hit it; keep it off
            # info/warning to avoid log spam), matching tunnel/open.
            logger.debug("ssh/open: nothing to open for env %s", env_id)
            return Response(status_code=404)
        return RedirectResponse(url=link, status_code=307)

    # --- headlamp logs redirect ---------------------------------------------------------

    @app.get("/logs/{env_id}")
    async def logs_open(env_id: str) -> Response:
        # UNAUTHENTICATED (no auth dependency; the module docstring holds the open set): the
        # operator follows this link from a Telegram message, in a browser, which carries no
        # token; the controller Service is published LAN-only (isPublic: false) and the
        # target is the operator's own Headlamp (D171). The path is
        # deliberately NOT under /environments/{env_id}/ — the whole point is a SHORT url, since an
        # unbounded Headlamp deep link in the message body is what pushes the env-detail card past
        # Telegram's 4096-char cap.
        #
        # NO ENV LOOKUP, BY DESIGN — do not "helpfully" resolve the env here. The target is a pure
        # substitution into a fixed, operator-owned template, so there is nothing to resolve: an
        # unknown id still 307s (Headlamp just renders an empty view, a perfectly good answer), and
        # a stopped/error env still 307s — logs are exactly what the operator wants for an env that
        # is NOT healthy, which is why the bot renders this link on the setup-FAILED block. A lookup
        # would buy nothing and would turn an open route into an env-existence oracle (307 = exists,
        # 404 = does not).
        #
        # The env id is therefore caller-supplied and unvalidated, but it cannot split the response:
        # RedirectResponse percent-quotes the Location value (starlette quote(), whose safe set
        # excludes CR/LF and space), so a hostile path segment is encoded, not honoured.
        #
        # The ONE failure is an unconfigured template ⇒ a BARE 404, no body: an open route must not
        # leak the controller's problem vocabulary (the tunnel_open policy above). Unlike
        # tunnel_open, that 404 conflates nothing — this route has no other failure mode.
        link = context.config.headlamp_logs_link(env_id)
        if link is None:
            # Debug-only (PUBLIC unauthenticated endpoint — scanners will hit it; keep it off
            # info/warning to avoid log spam), matching tunnel/open.
            logger.debug("logs: no headlampLogsUrl configured (env %s)", env_id)
            return Response(status_code=404)
        return RedirectResponse(url=link, status_code=307)

    # --- sessions (per-env proxy to the worker) ----------------------------------------

    @app.get(
        "/environments/{env_id}/sessions",
        response_model=SessionListResponse,
        dependencies=operator_only,
    )
    async def list_sessions(env_id: str) -> SessionListResponse:
        return await context.session_service.list(env_id)

    @app.get(
        "/environments/{env_id}/sessions/cwds",
        response_model=SessionCwdsResponse,
        dependencies=operator_only,
    )
    async def list_session_cwds(env_id: str) -> SessionCwdsResponse:
        # Not a proxy: the controller computes the list off the share, in every env status.
        return await context.launch_cwd_service.list(env_id)

    @app.post(
        "/environments/{env_id}/sessions",
        response_model=SessionOpResult,
        dependencies=operator_only,
    )
    async def start_session(
        env_id: str, body: SessionStartRequest | None = None
    ) -> SessionOpResult:
        # The body is fully optional (a body-less POST must not 422 — today's callers + the
        # bot's empty-set fallback rely on it). It forwards verbatim: the controller validates
        # neither the chosen launch cwd (the worker owns that rule, D091) nor the first
        # instruction, which the worker hands the launched session as its opening user turn.
        return await context.session_service.start(env_id, body)

    @app.delete(
        "/environments/{env_id}/sessions/{name}", status_code=204, dependencies=operator_only
    )
    async def stop_session(env_id: str, name: str) -> Response:
        await context.session_service.stop(env_id, name)
        return Response(status_code=204)

    # --- headless session drive (per-env proxy to the worker, slice 075) ----------------
    # Stateless proxy, mirroring the lifecycle ops above. Headless-only ops carry `headless`
    # in the path; status/end/list stay on the unified `/sessions/…` block (end is the DELETE
    # above; list is the GET above — `mode` rides through the SessionView/StatusSnapshot models).
    # Registered AFTER `/sessions/cwds` so the literal cwds route keeps precedence over
    # `/sessions/{name}`.

    @app.post(
        "/environments/{env_id}/sessions/headless",
        response_model=StatusSnapshot,
        dependencies=operator_only,
    )
    async def create_headless_session(
        env_id: str, body: HeadlessCreateRequest | None = None
    ) -> StatusSnapshot:
        # The body is fully optional (a body-less POST must not 422); the chosen create fields
        # forward verbatim to the worker (D091/CT-14).
        return await context.session_service.create_headless(env_id, body)

    @app.post(
        "/environments/{env_id}/sessions/headless/{name}/messages",
        status_code=202,
        dependencies=operator_only,
    )
    async def send_headless_message(env_id: str, name: str, body: HeadlessSendRequest) -> Response:
        # 202 passthrough, no body (CT-25). A worker 409 session-busy surfaces as a distinct ①
        # 409 (session-busy type), not conflated with the env-not-running 409 conflict.
        await context.session_service.send(env_id, name, body)
        return Response(status_code=202)

    @app.get(
        "/environments/{env_id}/sessions/headless/{name}/response",
        dependencies=operator_only,
    )
    async def stream_headless_response(
        env_id: str,
        name: str,
        wait_ms: int | None = Query(None, alias="waitMs"),
        offset: int | None = Query(None),
        response_format: Annotated[
            ResponseFormat | Literal[""] | None, Query(alias="format")
        ] = None,
    ) -> StreamingResponse:
        # Surface ①'s one *passthrough* stream (CT-30): the worker SSE is streamed straight
        # through a FastAPI StreamingResponse over an httpx streaming GET on a dedicated client
        # (read timeout > worker heartbeat). The upstream status is verified before the first
        # byte, so a non-200 raises a problem+json here (no partial stream) rather than leaking a
        # 200 empty SSE.
        # The worker serves an empty `format` as its default, as absent (worker-api.md).
        frames = await context.session_service.response(
            env_id, name, wait_ms, offset, response_format or None
        )
        return StreamingResponse(frames, media_type="text/event-stream")

    @app.get(
        "/environments/{env_id}/sessions/headless/{name}/log",
        response_model=SessionLogResponse,
        dependencies=operator_only,
    )
    async def read_headless_log(
        env_id: str,
        name: str,
        head: int | None = Query(None),
        tail: int | None = Query(None),
    ) -> SessionLogResponse:
        return await context.session_service.get_log(env_id, name, head, tail)

    @app.post(
        "/environments/{env_id}/sessions/headless/{name}/interrupt",
        status_code=204,
        dependencies=operator_only,
    )
    async def interrupt_headless_session(env_id: str, name: str) -> Response:
        await context.session_service.interrupt(env_id, name)
        return Response(status_code=204)

    @app.get(
        "/environments/{env_id}/sessions/{name}",
        response_model=StatusSnapshot,
        dependencies=operator_only,
    )
    async def get_session_status(
        env_id: str, name: str, wait_ms: int | None = Query(None, alias="waitMs")
    ) -> StatusSnapshot:
        # Unified status snapshot (both kinds); `mode` forwarded. Wake-on-idle waitMs is capped
        # worker-side at 10 s, safely under the shared 15 s worker client — so it stays buffered.
        return await context.session_service.status(env_id, name, wait_ms)

    # --- projects (slices 076, 238) ---------------------------------------------------
    # The list is the controller's own, read off the share in any env status (unknown env → 404;
    # a malformed project.yaml → 500). The run is a stateless proxy exactly like the
    # tunnel/session proxies, with the same env-gating (unknown env → 404, not-running → 409, no
    # pod-IP/worker-unreachable → 502): a worker 404 (unknown verb/component) → 404, a worker 500
    # (malformed manifest) → 500; a command that RUNS but FAILS is a normal 200 (ok=false).

    @app.get(
        "/environments/{env_id}/projects",
        response_model=ProjectListResponse,
        dependencies=operator_only,
    )
    async def list_projects(env_id: str) -> ProjectListResponse:
        return await context.project_service.list(env_id)

    @app.post(
        "/environments/{env_id}/projects/{verb}",
        response_model=ProjectCommandResult,
        dependencies=operator_only,
    )
    async def run_project_command(
        env_id: str, verb: str, body: ProjectCommandRequest | None = None
    ) -> ProjectCommandResult:
        # The body is fully optional (a body-less POST must not 422 — absent ⇒ all components);
        # the chosen `project` selector forwards verbatim. The `{verb}` is proxied one-for-one, so
        # an unknown verb is the worker's 404 (mapped to a controller 404), not validated here.
        return await context.project_service.run(env_id, verb, body.project if body else None)

    # --- repos -------------------------------------------------------------------------

    @app.get("/repos", dependencies=operator_only)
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
                502, ProblemType.github_unreachable, "GitHub is unreachable", detail=str(exc)
            ) from exc

    @app.get("/repos/recent", dependencies=operator_only)
    async def recent_repos() -> ListResponse:
        items = await anyio.to_thread.run_sync(context.repo_service.recents)
        return ListResponse(items=items)

    # --- profiles & capacity -----------------------------------------------------------

    @app.get("/profiles", response_model=ListResponse[ProfileItem], dependencies=operator_only)
    def list_profiles() -> ListResponse[ProfileItem]:
        items = [
            ProfileItem(
                name=name,
                default_memory_limit=profile_memory_limit(profile),
            )
            for name, profile in context.config.profiles.items()
        ]
        return ListResponse[ProfileItem](items=items)

    @app.get("/capacity", response_model=CapacityView, dependencies=operator_only)
    async def capacity() -> CapacityView:
        return await anyio.to_thread.run_sync(context.capacity.capacity)

    # --- timers (per-project scheduled prompts, 227) ------------------------------------
    # Two families over one store. `/timers` is the fleet's, operator-only, and names any project by
    # `repo`. `/environments/{env_id}/timers` is also an env's own (`timers` self-action): it names
    # no repo and serves only the env's project, so a timer id of any other project is a 404 there,
    # never a 403. Reads are in-memory; a create or delete writes the share, so it runs off the
    # loop, as do a run log's read and the env family's read of the env's record.

    @app.get("/timers", response_model=ListResponse[Timer], dependencies=operator_only)
    def list_timers(repo: str | None = None) -> ListResponse[Timer]:
        return ListResponse[Timer](items=context.timers.list(repo))

    @app.post("/timers", response_model=Timer, dependencies=operator_only)
    async def create_timer(body: CreateTimerRequest) -> Timer:
        return await anyio.to_thread.run_sync(context.timers.create, body.repo, body)

    @app.get("/timers/{timer_id}", response_model=Timer, dependencies=operator_only)
    def get_timer(timer_id: str) -> Timer:
        return context.timers.get(timer_id)

    @app.delete("/timers/{timer_id}", status_code=204, dependencies=operator_only)
    async def delete_timer(timer_id: str) -> Response:
        await anyio.to_thread.run_sync(context.timers.delete, timer_id)
        return Response(status_code=204)

    @app.get("/timers/{timer_id}/log", response_model=TimerLog, dependencies=operator_only)
    async def get_timer_log(timer_id: str, record: TimerLogRecord | None = None) -> TimerLog:
        return await anyio.to_thread.run_sync(context.timers.log, timer_id, record)

    # `async def`: the run it starts is a task on the event loop the scheduler's runs share.
    @app.post(
        "/timers/{timer_id}/run", response_model=Timer, status_code=202, dependencies=operator_only
    )
    async def run_timer(timer_id: str) -> Timer:
        return context.timers.project(await context.timer_scheduler.run_now(timer_id))

    @app.get(
        "/environments/{env_id}/timers",
        response_model=ListResponse[Timer],
        dependencies=timers_auth,
    )
    async def list_environment_timers(env_id: str) -> ListResponse[Timer]:
        items = await anyio.to_thread.run_sync(context.timers.list_for_env, env_id)
        return ListResponse[Timer](items=items)

    @app.post("/environments/{env_id}/timers", response_model=Timer, dependencies=timers_auth)
    async def create_environment_timer(env_id: str, body: CreateEnvironmentTimerRequest) -> Timer:
        return await anyio.to_thread.run_sync(context.timers.create_for_env, env_id, body)

    @app.delete(
        "/environments/{env_id}/timers/{timer_id}", status_code=204, dependencies=timers_auth
    )
    async def delete_environment_timer(env_id: str, timer_id: str) -> Response:
        await anyio.to_thread.run_sync(context.timers.delete_for_env, env_id, timer_id)
        return Response(status_code=204)

    # --- prompt runs (237) ------------------------------------------------------------------
    # A timer's run on demand, operator-only like `/timers`. `async def`: the run it starts is a
    # task on the event loop the timers' runs share.

    @app.post(
        "/prompt-runs",
        response_model=PromptRunAccepted,
        status_code=202,
        dependencies=operator_only,
    )
    async def run_prompt(body: CreatePromptRunRequest) -> PromptRunAccepted:
        return PromptRunAccepted(run_id=await context.standalone_runs.start(body))

    # --- clients (the named-client credential lifecycle, 187) ---------------------------
    # Surface ①'s named clients come in two halves, and both are listed here: the chart-provisioned
    # static ones (`KUBECODER_CLIENT_TOKEN_<NAME>`, revoked by dropping the chart entry and
    # redeploying) and the minted ones in the durable store, which this section mints and revokes.
    # `operator_only` because authorization on surface ① is flat (D224) — every named client is
    # unrestricted, so any of them may mint and revoke.

    def _refuse_chart_provisioned(exc: ClientNameRefused) -> ProblemException:
        # The name passed `_client_name` before the store saw it, so blank and malformed are
        # already answered: a refusal reaching here is the static-name one.
        return ProblemException(
            409,
            ProblemType.conflict,
            "that client is chart-provisioned",
            detail=str(exc),
        )

    def _refuse_unreadable_store(exc: ClientCredentialStoreUnreadable) -> ProblemException:
        # A stated answer, not a 500 and not a silent success: the store is there and unread, so
        # this write would destroy the records on disk. Told apart from the chart-provisioned 409
        # above by its title — that one is about the NAME, and the operator fixes it by choosing
        # another; this one is about the FILE, and no name gets past it until the controller has
        # been restarted over a readable one.
        return ProblemException(
            409,
            ProblemType.conflict,
            "the minted client store is unreadable",
            detail=str(exc),
        )

    def _client_name(name: str) -> str:
        try:
            return validate_client_name(name)
        except ClientNameRefused as exc:
            raise ProblemException(
                422, ProblemType.validation_error, "invalid client name", detail=str(exc)
            ) from exc

    @app.get("/clients", response_model=ListResponse[ClientItem], dependencies=operator_only)
    def list_clients() -> ListResponse[ClientItem]:
        # Both halves in one order, each saying which it is, because only a minted record is
        # revocable here. A name cannot appear twice: the store drops a record a static client
        # shadows when it opens (`ClientCredentialStore.__init__`).
        items = [
            ClientItem(name=name, source=ClientSource.static)
            for name in context.settings.clients.names
        ] + [
            ClientItem(name=name, source=ClientSource.minted)
            for name in context.client_credentials.names
        ]
        return ListResponse[ClientItem](items=sorted(items, key=lambda item: item.name))

    @app.post("/clients", response_model=MintedClientCredential, dependencies=operator_only)
    async def mint_client_credential(body: MintClientCredentialRequest) -> MintedClientCredential:
        # The credential is on the wire here and nowhere else, ever — the store keeps its digest,
        # so nothing can return it a second time (D224). Nothing logs it either.
        name = _client_name(body.name)
        try:
            issued = await anyio.to_thread.run_sync(context.client_credentials.issue, name)
        except ClientNameRefused as exc:
            raise _refuse_chart_provisioned(exc) from exc
        except ClientCredentialStoreUnreadable as exc:
            raise _refuse_unreadable_store(exc) from exc
        logger.info(
            "minted a surface ① credential for client %s (replaced an existing record: %s)",
            issued.name,
            issued.replaced,
        )
        return MintedClientCredential(
            name=issued.name, credential=issued.credential, replaced=issued.replaced
        )

    @app.delete("/clients/{name}", status_code=204, dependencies=operator_only)
    async def revoke_client_credential(name: str) -> Response:
        # Immediate, with no restart: the record leaves the set `resolve` scans before this
        # returns, so the revoked credential fails the very next request.
        client = _client_name(name)
        try:
            revoked = await anyio.to_thread.run_sync(context.client_credentials.revoke, client)
        except ClientNameRefused as exc:
            raise _refuse_chart_provisioned(exc) from exc
        except ClientCredentialStoreUnreadable as exc:
            raise _refuse_unreadable_store(exc) from exc
        if not revoked:
            raise ProblemException(
                404, ProblemType.not_found, f"no minted credential for client {client!r}"
            )
        logger.info("revoked the surface ① credential for client %s", client)
        return Response(status_code=204)

    # --- client enrollment (187) --------------------------------------------------------
    # R4's bootstrap: a machine holding NO credential has no bearer to present, so the two routes
    # it calls — park a request, collect the answer — are UNAUTHENTICATED (no auth dependency; the
    # module docstring holds the full open set). Neither mints: parking hands back an id and a
    # verification code, and the credential appears only when the operator, comparing that code
    # against the screen in front of them, calls the guarded approval below. The Service is
    # published LAN-only (isPublic: false, D171), so the open pair is reachable from the LAN and a
    # human still stands between every request and every credential.

    @app.post("/clients/enrollments", response_model=ClientEnrollmentTicket)
    def request_client_enrollment(body: EnrollClientRequest) -> ClientEnrollmentTicket:
        name = _client_name(body.name)
        if context.client_credentials.is_static(name):
            # Refused HERE, not at approval: a chart-provisioned name keys durable per-client state
            # and an unauthenticated caller must not be able to put that name in front of the
            # operator at all (V19).
            raise ProblemException(
                409,
                ProblemType.conflict,
                "that client is chart-provisioned",
                detail=(
                    f"{name!r} is a chart-provisioned client: its credential comes from the chart "
                    "and is never enrolled or minted here"
                ),
            )
        # Whether the name already holds a record rides the operator's prompt and NOT this
        # response: answering it here would publish, to an unauthenticated caller, the client list
        # `GET /clients` keeps behind the guard.
        replaces = name in context.client_credentials.names
        try:
            request = context.enrollments.park(name, replaces_existing=replaces)
        except EnrollmentCapacityReached as exc:
            raise ProblemException(
                409, ProblemType.conflict, "too many pending enrollment requests", detail=str(exc)
            ) from exc
        # The operator's prompt is downstream of this frame, and only of it: the bot renders
        # approve/deny from what the announcement carries, with no follow-up fetch.
        context.fleet_stream_hub.publish_enrollment(request)
        logger.info("parked an enrollment request for client %s", request.name)
        return ClientEnrollmentTicket(
            request_id=request.request_id,
            verification_code=request.verification_code,
            name=request.name,
        )

    @app.get("/clients/enrollments/{request_id}", response_model=ClientEnrollmentStatus)
    def client_enrollment_status(request_id: str) -> ClientEnrollmentStatus:
        # UNAUTHENTICATED, and the id is the only secret guarding it — which is why it is 128 bits
        # of randomness (`client_enrollment.REQUEST_ID_ENTROPY_BYTES`). The four outcomes a client
        # tells apart are R7's: `pending`, `approved` carrying the credential, `denied`, and `gone`.
        # This read BURNS an approved request, so the credential is on the wire exactly once.
        outcome = context.enrollments.collect(request_id)
        return ClientEnrollmentStatus(
            state=outcome.state, name=outcome.name, credential=outcome.credential
        )

    @app.post(
        "/clients/enrollments/{request_id}/approve", status_code=204, dependencies=operator_only
    )
    async def approve_client_enrollment(request_id: str) -> Response:
        # The mint, and the only one nobody typed a name for: the operator approved THIS request,
        # having compared its verification code. `issue` replaces any record the name already held,
        # so a re-enrolment kills the old credential as it lands (V18). The credential never comes
        # back here — it waits for the asking machine's poll — so nothing this route returns or
        # logs could carry it into Telegram.
        try:
            approved = await anyio.to_thread.run_sync(
                context.enrollments.approve, request_id, context.client_credentials.issue
            )
        except ClientCredentialStoreUnreadable as exc:
            # `issue` raises under the enrollment lock, before the request is marked approved, so
            # the request is left PENDING rather than spent: the asking machine's poll keeps
            # reading `pending` instead of a settled answer, and this fault burns nothing the
            # operator was mid-approval on. It is not what carries across the restart the recovery
            # needs — the parked set is process state, not share state (`client_enrollment.py`) —
            # so the machine that asked enrols again once the file is readable.
            raise _refuse_unreadable_store(exc) from exc
        if approved is None:
            raise ProblemException(
                404, ProblemType.not_found, "that enrollment request is no longer pending"
            )
        logger.info("approved the enrollment of client %s", approved.name)
        return Response(status_code=204)

    @app.post("/clients/enrollments/{request_id}/deny", status_code=204, dependencies=operator_only)
    def deny_client_enrollment(request_id: str) -> Response:
        denied = context.enrollments.deny(request_id)
        if denied is None:
            raise ProblemException(
                404, ProblemType.not_found, "that enrollment request is no longer pending"
            )
        logger.info("denied the enrollment of client %s", denied.name)
        return Response(status_code=204)

    # --- catalog (read-only, UNAUTHENTICATED) ------------------------------------------
    # The in-pod-facing config.yaml-authoring view (D182). No auth dependency: 200 with no bearer
    # AND with an invalid one. Services/toolchains/profiles are a pure read of the mounted config
    # (D058), emitted in config-file order; the secret NAMES are a live keys-only read of the
    # catalog Secret (D031), and the deployment-wide secrets are the config's ``secrets`` map
    # inverted.

    def _catalog_secrets() -> tuple[list[str], dict[str, list[str]]]:
        # Blocking cluster read (SecretCatalog.names() → get_secret), so the route runs it off the
        # loop. Neither a Secret's data keys nor the inverted map has a config-file order, so both
        # are sorted for a stable payload.
        catalog = SecretCatalog(context.k8s, context.settings.catalog_secret_name)
        try:
            names = sorted(catalog.names(required_catalog_keys(context.config)))
        except CatalogUnavailable:
            # Ruling A: an unreadable/incomplete catalog degrades `secrets` to empty and still
            # answers 200 — /catalog never returns an error status. The deployment-wide secrets
            # empty with it: an env composed against an unusable catalog comes up on the recovery
            # floor, which carries none of them. The other sections are unaffected.
            return [], {}
        variables: dict[str, list[str]] = {}
        for env_var, key in sorted(context.config.secrets.items()):
            variables.setdefault(key, []).append(env_var)
        return names, dict(sorted(variables.items()))

    @app.get("/catalog", response_model=CatalogView)
    async def catalog() -> CatalogView:
        secrets, deployment_secrets = await anyio.to_thread.run_sync(_catalog_secrets)
        return CatalogView(
            services=[
                CatalogServiceView(
                    name=name,
                    description=service.description,
                    ports=[CatalogPortView(port=p.port, type=p.type) for p in service.ports],
                    memory_limit=sidecar_memory_limit(service),
                    mount_work=service.mount_work,
                )
                for name, service in context.config.services.items()
            ],
            toolchains=[
                CatalogToolchainView(
                    name=name,
                    description=toolchain.description,
                    ports=[CatalogPortView(port=p.port, type=p.type) for p in toolchain.ports],
                    memory_limit=sidecar_memory_limit(toolchain),
                    home_overlays=list(toolchain.home_overlays),
                )
                for name, toolchain in context.config.toolchains.items()
            ],
            secrets=secrets,
            deployment_secrets=deployment_secrets,
            profiles=list(context.config.profiles),
        )

    # --- KubeCoder's own address ---------------------------------------------------------

    @app.get("/address", response_model=ControllerAddress)
    async def own_address() -> ControllerAddress:
        # UNAUTHENTICATED (no auth dependency; the module docstring holds the open set): the
        # `manual` container beside this one asks it and holds no credential. It gives away nothing:
        # whoever can call this reaches KubeCoder already.
        return ControllerAddress(
            base_url=context.own_address.base_url, manual_url=context.own_address.manual_url
        )

    # --- KubeCoder's root certificate ----------------------------------------------------

    @app.get("/ca.crt")
    async def root_certificate() -> Response:
        # UNAUTHENTICATED (no auth dependency; the module docstring holds the open set): whoever
        # installs the root fetches it in a browser, which carries no token. It is public, as every
        # certificate is. Both failures are bare, as on the other open routes.
        authority = context.certificate_authority
        if authority is None:
            return Response(status_code=404)
        try:
            root = await anyio.to_thread.run_sync(authority.root_pem)
        except CertificateAuthorityError as exc:
            logger.error("the root certificate is unavailable: %s", exc)
            return Response(status_code=503)
        # `inline`, so that a browser that installs certificates itself goes by the type; the others
        # save the file, under this name.
        return Response(
            content=root,
            media_type="application/x-x509-ca-cert",
            headers={"Content-Disposition": 'inline; filename="KubeCoder-root.crt"'},
        )

    return app
