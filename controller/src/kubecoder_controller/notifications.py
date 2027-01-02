"""Surface ③ (server→client leg) — the controller's long-lived SSE subscriber to each
running env's worker ``GET /notifications`` stream (slice 004).

The controller dials in as the SSE *client* (D002 holds — no worker→controller call is
introduced) and acts on the forwards the worker pushes:

- a ``notification`` forward → hand the message verbatim to surface ①'s fleet-stream
  notification channel, through
  :class:`~kubecoder_controller.change_reconciler.ChangeReconciler`;
- a ``status-changed`` poke (the worker's status changed — setup / session / tunnel / sshd /
  https) →
  invalidate + re-pull the worker's ``GET /status`` into the in-memory
  :class:`~kubecoder_controller.live.WorkerStatusCache`, then reconcile + re-render (slice 044)
  and hand a worker still reporting ``awaiting-identity`` its SSH host identity (slice 170), and
  one reporting ``awaiting-certificate`` its HTTPS certificate.
  The pulled session set lands in the cache and nowhere else. The poke is payload-less and is
  never the data source — the data is the ``/status`` pull. The same pull seeds the cache on
  subscriber connect; the entry is evicted on every exit from running-and-reachable (a failed
  pull, a dropped stream, the env leaving running, or the controller shutting down). Pulling
  ``/status`` (controller → worker) is still consistent with D002, which only forbids a
  *worker → controller* surface.

The env's last activity (slice 243) is the one thing this path writes to disk, into the env's
``metadata.json`` through :meth:`~kubecoder_controller.metadata.MetadataStore.record_activity`:
each pull folds in the worker's ``activity.lastUsedAt``, and each eviction of an entry that said
the env was in use records the eviction's own moment — the controller can no longer see that use,
and it ran at least that long. That eviction then reconciles the env, because it takes the env out
of use: nothing else would publish the projection that says so.

Two collaborators:

- :class:`NotificationSubscriber` — a cleanly injectable per-env unit. It resolves the env's
  ``(pod_ip, control-token)`` off-thread (the read touches k8s/disk), opens the SSE stream,
  parses it line-by-line (httpx does not parse SSE), dispatches each frame, and reconnects with
  bounded exponential backoff. All collaborators (stream source, the emit sink, the blocking
  resolve helper, ``sleep``, the backoff) are injected, so it runs with no network and no live
  loop dependency.

- :class:`NotificationSubscriptionManager` — owns one subscriber ``asyncio.Task`` per running
  env on the FastAPI lifespan event loop. It learns of running-env changes from the watch's
  single ``on_change`` hook (composed alongside the reconciler) via a thread-safe wake onto the
  loop, actively re-dials every already-running env on startup, and cancels + joins all tasks at
  shutdown under a bounded ``wait_for``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime

import anyio.to_thread
import httpx
from pydantic import ValidationError

from kubecoder_contracts import (
    AgentNotificationForward,
    EnvStatus,
    NotificationKind,
)

from .auth import read_control_token
from .k8s import K8sClient
from .live import LiveCache, WorkerStatusCache
from .metadata import MetadataStore
from .store import EnvironmentStore
from .worker_client import CONTROL_PORT, WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)

# A dedicated streaming-client timeout: a finite read timeout (~3× the worker's 20s keepalive)
# so a stalled/half-open stream — a missed keepalive — trips ``httpx.ReadTimeout`` and triggers
# a reconnect, rather than hanging forever (V22). Explicitly NOT the shared 15s worker client.
STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=5.0, pool=5.0)

BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 30.0
STOP_JOIN_TIMEOUT_SECONDS = 5.0

# A resolved target: the env's in-cluster pod IP + its per-env control token.
ResolveResult = tuple[str, str]
# A stream source: given (pod_ip, token), an async context manager yielding SSE text lines.
StreamSource = Callable[[str, str], AbstractAsyncContextManager["AsyncIterator[str]"]]
EmitSink = Callable[[str, str], None]
# A ``status-changed`` wire poke drives a reconcile of the env: the injected synchronous,
# disk-reading ChangeReconciler.reconcile (run off-thread). Named distinctly from the manager's
# watch-driven on_env_changed/_reconcile_env task-lifecycle plumbing (slice 031, D097).
ReconcileSink = Callable[[str], None]
# A ``refresh`` invalidates + re-pulls the env's worker ``GET /status`` into the worker-status
# cache, then reconciles — run by the subscriber on connect + on each status-changed poke (slice
# 044). Async: the pull runs on the loop; resolve + reconcile hop off-thread inside it. A failed
# pull / unresolvable env evicts the entry (no stale data survives), never raising.
RefreshSink = Callable[[str], Awaitable[None]]
# An ``evict`` drops the env's worker-status cache entry — called on the subscriber's stream-down
# path (chokepoint B) so a dropped SSE stream never leaves stale detail. Async: an entry that said
# the env was in use records its last activity and reconciles, both off-thread, on the way out.
EvictSink = Callable[[str], Awaitable[None]]
# The refresh's second consumer (slice 170): a worker that just reported ``awaiting-identity`` is
# handed its SSH host identity here rather than waiting for the renewal loop's tick. Async, and
# contained on its own side — ``_refresh`` never raises.
SshIdentitySink = Callable[[str], Awaitable[None]]
# The third, on the same terms: a worker that waits for its HTTPS certificate.
HttpsCertificateSink = Callable[[str], Awaitable[None]]


class Backoff:
    """Bounded exponential backoff: doubles from ``base`` to ``cap``, resettable to base on a
    successful connect (so a healthy reconnect returns to base cadence)."""

    def __init__(
        self, base: float = BACKOFF_BASE_SECONDS, cap: float = BACKOFF_CAP_SECONDS
    ) -> None:
        self._base = base
        self._cap = cap
        self._current = base

    def reset(self) -> None:
        self._current = self._base

    def next(self) -> float:
        delay = self._current
        self._current = min(self._current * 2, self._cap)
        return delay


class NotificationSubscriber:
    """A long-lived SSE subscriber for one env: dial → parse → dispatch → reconnect."""

    def __init__(
        self,
        env_id: str,
        *,
        open_stream: StreamSource,
        resolve: Callable[[str], ResolveResult | None],
        emit: EmitSink,
        refresh: RefreshSink,
        evict: EvictSink,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff: Backoff | None = None,
    ) -> None:
        self._env_id = env_id
        self._open_stream = open_stream
        self._resolve = resolve
        self._emit = emit
        # ``refresh``: invalidate + re-pull /status into the cache, then reconcile (on connect +
        # on each status-changed poke). ``evict``: drop the cache entry on a stream-down
        # (slice 044).
        self._refresh = refresh
        self._evict = evict
        self._sleep = sleep
        self._backoff = backoff or Backoff()

    async def run(self) -> None:
        """Dial the env's stream and consume it forever, reconnecting with backoff, until the
        task is cancelled (the manager cancels it when the env leaves running)."""
        try:
            while True:
                await self._dial_once()
        except asyncio.CancelledError:
            logger.info("notification subscription closed env=%s", self._env_id)
            raise

    async def _dial_once(self) -> None:
        """One resolve→connect→consume attempt; sleep one backoff step before returning so the
        caller's loop re-dials at the backoff cadence."""
        try:
            # The resolve helper reads k8s/disk; never call it inline on the loop.
            target = await anyio.to_thread.run_sync(self._resolve, self._env_id)
            if target is None:
                # Env briefly not resolvable (no pod IP / Secret late) — back off and retry.
                await self._sleep(self._backoff.next())
                return
            pod_ip, token = target
            await self._consume(pod_ip, token)
            logger.info("notification stream closed env=%s; reconnecting", self._env_id)
        except asyncio.CancelledError:
            raise
        except httpx.ReadTimeout:
            logger.info("notification stream stalled env=%s; reconnecting", self._env_id)
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "notification stream env=%s returned %s; reconnecting",
                self._env_id,
                exc.response.status_code,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "notification stream env=%s transport error: %s; reconnecting",
                self._env_id,
                exc,
            )
        except Exception:  # noqa: BLE001 — never let a subscriber task die while the env runs
            logger.exception("notification subscriber env=%s raised; reconnecting", self._env_id)
        # Chokepoint B (slice 044): the stream is down (clean EOF or any of the caught failures
        # above) — the cached worker status is now stale and must not be projected as fresh. Evict
        # before the backoff sleep; a successful reconnect re-seeds via the connect hook. (The
        # ``target is None`` early-return above does NOT reach here — there is nothing to evict for
        # an env that never established a stream; the refresh sink owns resolve-None eviction.)
        logger.debug("cleared worker status env=%s (stream down)", self._env_id)
        await self._evict(self._env_id)
        await self._sleep(self._backoff.next())

    async def _consume(self, pod_ip: str, token: str) -> None:
        """Open the SSE stream and dispatch every frame until EOF / timeout / error."""
        async with self._open_stream(pod_ip, token) as lines:
            logger.info("notification subscription established env=%s", self._env_id)
            self._backoff.reset()
            # Seed-on-connect (slice 044, CT-04): pull /status into the cache + reconcile right
            # after the stream establishes, so a setup that finished before the subscriber
            # attached still projects fresh detail. Same pull+reconcile path as the status-changed
            # poke, so the change-gate dedups a spurious re-render when the baseline matches.
            await self._refresh(self._env_id)
            buffer: list[str] = []
            async for line in lines:
                if line == "":
                    await self._flush(buffer)
                    buffer = []
                    continue
                if line.startswith(":"):
                    continue  # comment / keepalive
                if line.startswith("data:"):
                    buffer.append(line[len("data:") :].removeprefix(" "))
                # other SSE fields (event:/id:/retry:) are not used on this leg → ignore
            # a trailing event with no terminating blank line still flushes on EOF
            await self._flush(buffer)

    async def _flush(self, buffer: list[str]) -> None:
        if not buffer:
            return
        raw = "\n".join(buffer)
        try:
            forward = AgentNotificationForward.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning(
                "notification frame env=%s failed validation; skipping: %s", self._env_id, exc
            )
            return
        await self._dispatch(forward)

    async def _dispatch(self, forward: AgentNotificationForward) -> None:
        if forward.kind == NotificationKind.notification:
            if forward.message is None:
                logger.warning("notification forward without message env=%s", forward.env_id)
                return
            self._emit(forward.env_id, forward.message)
            return
        if forward.kind == NotificationKind.status_changed:
            # A payload-less poke — the worker's status changed (setup / session / tunnel; no
            # message is the normal shape): invalidate + re-pull /status into the cache, then
            # reconcile + re-render (slice 044, CT-03). The poke is never the data source — the
            # data is the /status pull. ``refresh`` itself hops resolve + reconcile off-thread.
            await self._refresh(forward.env_id)
            return


async def _sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    """The response's text lines, split on LF alone with a trailing CR stripped: the worker's JSON
    writes U+0085 raw, which ``aiter_lines`` (``str.splitlines`` semantics) would take for a line
    end."""
    pending = b""
    async for chunk in response.aiter_bytes():
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for raw in lines:
            yield raw.decode("utf-8", errors="replace").removesuffix("\r")
    if pending:
        yield pending.decode("utf-8", errors="replace").removesuffix("\r")


def open_worker_stream(client: httpx.AsyncClient, control_port: int = CONTROL_PORT) -> StreamSource:
    """Build the production stream source: an httpx streaming GET of the worker's SSE endpoint
    on the pod IP + control port, yielding text lines."""

    def factory(pod_ip: str, token: str) -> AbstractAsyncContextManager[AsyncIterator[str]]:
        class _Stream:
            async def __aenter__(self) -> AsyncIterator[str]:
                self._cm = client.stream(
                    "GET",
                    f"http://{pod_ip}:{control_port}/notifications",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "text/event-stream",
                    },
                )
                response = await self._cm.__aenter__()
                response.raise_for_status()
                return _sse_lines(response)

            async def __aexit__(self, *exc: object) -> None:
                await self._cm.__aexit__(*exc)

        return _Stream()

    return factory


class NotificationSubscriptionManager:
    """Owns one :class:`NotificationSubscriber` task per running env on the lifespan loop.

    The watch's ``on_change`` (a plain-thread callback) only does a thread-safe wake onto the
    loop; all task-dict mutation and dialing happen on the single lifespan event loop, so the
    ``tasks`` map needs no lock.
    """

    def __init__(
        self,
        store: EnvironmentStore,
        metadata_store: MetadataStore,
        cache: LiveCache,
        worker_status_cache: WorkerStatusCache,
        k8s: K8sClient,
        client: httpx.AsyncClient,
        worker_client: WorkerClient,
        emit: EmitSink,
        reconcile: ReconcileSink,
        push_ssh_identity: SshIdentitySink,
        push_https_certificate: HttpsCertificateSink,
        *,
        open_stream: StreamSource | None = None,
    ) -> None:
        self._store = store
        self._metadata_store = metadata_store
        self._cache = cache
        self._worker_status_cache = worker_status_cache
        self._k8s = k8s
        self._worker_client = worker_client
        self._emit = emit
        self._reconcile = reconcile
        self._push_ssh_identity = push_ssh_identity
        self._push_https_certificate = push_https_certificate
        self._open_stream = open_stream or open_worker_stream(client)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._reconcile_tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopped = False

    async def start(self) -> None:
        """Capture the running loop and actively dial every already-running env (the startup
        re-dial — unlike the reconciler, which baselines silently)."""
        self._loop = asyncio.get_running_loop()
        running = await anyio.to_thread.run_sync(self._running_env_ids)
        for env_id in running:
            self._ensure(env_id)

    def on_env_changed(self, env_id: str) -> None:
        """Called from the watch thread: hop onto the loop thread-safely; do no work here.

        A change with no live loop to hop onto is a no-op, not an error. The watch threads are
        daemons that outlive ``WatchLoop.stop()`` (a thread parked in the retry backoff replays
        ``on_change`` after it), so one can fire past the lifespan's own shutdown — and the loop
        is another thread's object, so it can close between the check and the call, which is the
        RuntimeError."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_reconcile, env_id)
        except RuntimeError:
            return

    async def stop(self) -> None:
        """Cancel + join every subscriber task under a bounded wait (lifespan shutdown), then
        evict every entry left: the controller lets go of each live status here as surely as at
        any other eviction, so an env still in use records that moment."""
        self._stopped = True
        tasks = list(self._tasks.values()) + list(self._reconcile_tasks)
        self._tasks.clear()
        self._reconcile_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=STOP_JOIN_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning("notification subscribers did not stop within the join timeout")
        for env_id in sorted(self._worker_status_cache.env_ids()):
            await self._evict(env_id)

    # --- internals (loop thread only) --------------------------------------------------

    def _schedule_reconcile(self, env_id: str) -> None:
        """On the loop: spawn a tracked reconcile task (the running predicate reads disk, so it
        must be awaited off-thread, not run inline on the loop)."""
        if self._stopped:
            return
        task = asyncio.create_task(self._reconcile_env(env_id))
        self._reconcile_tasks.add(task)
        task.add_done_callback(self._reconcile_tasks.discard)

    async def _reconcile_env(self, env_id: str) -> None:
        """Ensure ≤1 task per env based on the running predicate. Idempotent. The predicate
        reads k8s/disk, so it runs off-thread; the dict mutation stays on the loop."""
        running = await anyio.to_thread.run_sync(self._is_running, env_id)
        if running:
            self._ensure(env_id)
        else:
            await self._drop(env_id)

    def _ensure(self, env_id: str) -> None:
        if self._stopped:
            return
        if env_id in self._tasks:
            return
        subscriber = NotificationSubscriber(
            env_id,
            open_stream=self._open_stream,
            resolve=self._resolve,
            emit=self._emit,
            refresh=self._refresh,
            evict=self._evict,
        )
        self._tasks[env_id] = asyncio.create_task(subscriber.run())

    async def _drop(self, env_id: str) -> None:
        # Chokepoint A (slice 044): an env that left running-and-reachable (stop/kill/delete/
        # reset-stop/crash-pod-gone, all observed via the watch) drops its worker-status entry —
        # UNCONDITIONALLY, even when no subscriber task exists (an env that went unreachable
        # before ever establishing a stream), so a stale entry never lingers. The task is
        # cancelled before the eviction's first await, so it cannot re-seed the entry behind it.
        task = self._tasks.pop(env_id, None)
        if task is not None:
            task.cancel()
        await self._evict(env_id)

    async def _evict(self, env_id: str) -> None:
        """Drop the env's worker-status entry — every exit from running-and-reachable comes here.
        An entry that said the env was in use records this moment as its last activity (slice
        243): the use ran at least this long, and the controller can no longer see it. An entry
        that did not records nothing, so a restart is never read as use.

        An in-use eviction then reconciles: the env has just gone out of use, and no reconcile
        follows any eviction site on its own — ``_drop`` runs after the watch's reconcile, and the
        others reconcile nothing. The reconcile reads the record this eviction moved, and runs
        whether or not the share took the write.

        Never raises: the subscriber evicts outside its own failure handling, so a reconcile that
        raises here is logged rather than ending the env's subscriber task."""
        status = self._worker_status_cache.pop(env_id)
        if status is None or not status.activity.in_use:
            return
        await self._record_activity(env_id, datetime.now(UTC))
        try:
            await anyio.to_thread.run_sync(self._reconcile, env_id)
        except Exception:  # noqa: BLE001 — never let a subscriber task die while the env runs
            logger.exception("env %s: the reconcile after an in-use eviction raised", env_id)

    async def _record_activity(self, env_id: str, at: datetime) -> None:
        """Fold ``at`` into the env's recorded last activity, off the loop. A share that refuses
        the write is logged and costs this one instant: the refresh and the eviction it rides on
        must not fail with it."""
        try:
            await anyio.to_thread.run_sync(self._metadata_store.record_activity, env_id, at)
        except OSError:
            logger.error(
                "env %s: could not record its last activity %s",
                env_id,
                at.isoformat(),
                exc_info=True,
            )

    async def _refresh(self, env_id: str) -> None:
        """Invalidate + re-pull the env's worker ``GET /status`` into the cache, reconcile, then
        push the SSH host identity and the HTTPS certificate to a worker still awaiting one
        (slice 044, slice 170). The async pull runs on the loop; resolve and reconcile each hop
        off-thread.

        A pulled ``activity.lastUsedAt`` is folded into the env's record before the entry is set
        and before the reconcile, so the reconcile reads the record the pull moved.

        Resolve-None (pod IP / Secret not yet available) or any pull failure — transport
        (``WorkerUnreachable``/``httpx.HTTPError``), a wrong-shape body (``ValidationError``),
        or a non-JSON 2xx body (``json.JSONDecodeError`` ⊂ ``ValueError`` from ``resp.json()``) —
        evicts the entry, so no stale data survives a failed pull. Never raises (the subscriber
        must keep running)."""
        target = await anyio.to_thread.run_sync(self._resolve, env_id)
        if target is None:
            await self._evict(env_id)
            return
        pod_ip, token = target
        try:
            status = await self._worker_client.get_status(pod_ip, token)
        except (WorkerUnreachable, httpx.HTTPError, ValidationError, ValueError) as exc:
            logger.warning(
                "worker /status pull failed env=%s: %s; clearing worker status", env_id, exc
            )
            await self._evict(env_id)
            return
        if status.activity.last_used_at is not None:
            await self._record_activity(env_id, status.activity.last_used_at)
        self._worker_status_cache.set(env_id, status)
        logger.debug("seeded worker status env=%s", env_id)
        await anyio.to_thread.run_sync(self._reconcile, env_id)
        # The pod-start half of the host-identity push (slice 170, §4.2 step 3): the poke that
        # brought us here is the worker's own ``awaiting-identity`` report, so the identity goes
        # out now. Reads the entry this refresh just seeded.
        await self._push_ssh_identity(env_id)
        await self._push_https_certificate(env_id)

    # --- blocking resolution (always run off-thread; touches k8s/disk) -----------------

    def _running_env_ids(self) -> list[str]:
        return [env.env_id for env in self._store.list(status=EnvStatus.running).items]

    def _is_running(self, env_id: str) -> bool:
        env = self._store.get(env_id)
        if env is None or env.status != EnvStatus.running:
            return False
        pod = self._cache.get_pod(env_id)
        return pod is not None and bool(pod.pod_ip)

    def _resolve(self, env_id: str) -> ResolveResult | None:
        """(pod IP, control token) for a running env, or ``None`` if not yet resolvable.

        Unlike :meth:`SessionService._resolve`, this never raises a ``ProblemException`` — the
        subscriber treats "not yet resolvable" as a retry-on-next-dial, not an error to surface.
        A failed Secret read is one of those: ``read_control_token`` is fail-closed, so an
        unreadable token skips the dial instead of escaping :meth:`_refresh`, which documents
        "never raises" yet calls this outside its own try.
        """
        env = self._store.get(env_id)
        if env is None or env.status != EnvStatus.running:
            return None
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = read_control_token(self._k8s, env_id)
        if token is None:
            return None
        return pod.pod_ip, token
