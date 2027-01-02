"""Tests for the controller's worker /notifications SSE subscriber + subscription manager.

Fakes only — no network, no cluster, no real worker/bot:

- the SSE stream is an injected async context manager yielding pre-baked text lines (or
  raising httpx.ReadTimeout/ConnectError on demand) in place of httpx;
- the emit sink is an injected recording callable (the subscriber takes emit(env_id, message),
  not an ChangeReconciler);
- sleep is injected so backoff is instant;
- the manager tests drive make_context + FakeCoreV1 + LiveCache directly with an injected
  stream factory, so no env ever opens a socket.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from kubecoder_contracts import (
    EditorState,
    EditorStatus,
    EnvActivity,
    HttpsState,
    HttpsStatus,
    SessionView,
    SshdState,
    SshdStatus,
    TunnelState,
    TunnelStatus,
    WorkerStatus,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.notifications import (
    Backoff,
    NotificationSubscriber,
    NotificationSubscriptionManager,
    open_worker_stream,
)
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    FakeCoreV1,
    RecordingFleetHub,
    UnreadableSecretCoreV1,
    make_context,
    session_entry,
    session_view,
    write_env,
    write_session_registry,
)


def _worker_status(
    env_id: str,
    *,
    setup_final: bool = False,
    sessions: list[SessionView] | None = None,
    in_use: bool = False,
    last_used_at: datetime | None = None,
) -> WorkerStatus:
    return WorkerStatus(
        env_id=env_id,
        phase="ready",
        code_tunnel=TunnelStatus(state=TunnelState.inactive),
        sshd=SshdStatus(state=SshdState.disabled),
        editor=EditorStatus(state=EditorState.starting),
        https=HttpsStatus(state=HttpsState.disabled),
        setup_final=setup_final,
        sessions=sessions or [],
        activity=EnvActivity(in_use=in_use, last_used_at=last_used_at),
    )


# --- fakes -----------------------------------------------------------------------------


class _EOF(Exception):
    """Sentinel a script step can raise to mean 'this dial ends with a clean EOF'."""


class FakeStream:
    """An injectable SSE stream source. Each call to the factory consumes the next scripted
    'dial': a list of lines to yield, OR an exception class to raise (mid-iteration), OR _EOF
    to end cleanly after the listed lines. Records how many dials were opened and the targets.
    """

    def __init__(self, dials: list[Any]) -> None:
        self._dials = dials
        self.opened: list[tuple[str, str]] = []  # (pod_ip, token) per dial

    def __call__(self, pod_ip: str, token: str) -> _StreamCtx:
        index = len(self.opened)
        self.opened.append((pod_ip, token))
        script = self._dials[index] if index < len(self._dials) else []
        return _StreamCtx(script)


def _as_exc(value: Any) -> BaseException | None:
    if isinstance(value, type) and issubclass(value, BaseException):
        return value("scripted")
    if isinstance(value, BaseException):
        return value
    return None


class _StreamCtx:
    def __init__(self, script: Any) -> None:
        self._script = script

    async def __aenter__(self) -> Any:
        # A bare exception script models a CONNECT failure (connect refused / non-2xx) — these
        # surface from the real client's context entry (open + raise_for_status), so raise here.
        # The subscriber must NOT have reset its backoff for a failed connect.
        exc = _as_exc(self._script)
        if exc is not None:
            raise exc
        return self._iter()

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def _iter(self) -> Any:
        for step in self._script:
            # An embedded exception models a MID-STREAM failure (e.g. ReadTimeout on a stalled
            # half-open stream) — it surfaces from the line iterator after a successful connect.
            exc = _as_exc(step)
            if exc is not None:
                raise exc
            yield step
        # falling off the end == clean EOF


class RecordingEmit:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, env_id: str, message: str) -> None:
        self.calls.append((env_id, message))


class RecordingReconcile:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, env_id: str) -> None:
        self.calls.append(env_id)


class RecordingRefresh:
    """An injectable async ``refresh`` sink: records every env-id it was asked to refresh (the
    subscriber calls it on connect + on each status-changed poke)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, env_id: str) -> None:
        self.calls.append(env_id)


class RecordingEvict:
    """An injectable async ``evict`` sink: records every env-id whose cache entry was dropped on
    a stream-down (chokepoint B)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, env_id: str) -> None:
        self.calls.append(env_id)


class FakeWorkerClient:
    """A worker-client double for the manager's refresh sink: returns a scripted WorkerStatus or
    raises a scripted exception from ``get_status``, and records each (pod_ip, token) pull.
    ``get_status`` is its only method, so a refresh that calls the worker for anything else
    raises AttributeError rather than passing."""

    def __init__(self, *, status: Any = None, raises: BaseException | None = None) -> None:
        self._status = status
        self._raises = raises
        self.calls: list[tuple[str, str]] = []

    async def get_status(self, pod_ip: str, token: str) -> Any:
        self.calls.append((pod_ip, token))
        if self._raises is not None:
            raise self._raises
        return self._status


async def _instant_sleep(_delay: float) -> None:
    return None


def _frame(payload: str) -> str:
    return f"data: {payload}"


def _subscriber(
    stream: FakeStream,
    emit: RecordingEmit | None = None,
    refresh: RecordingRefresh | None = None,
    evict: RecordingEvict | None = None,
    *,
    backoff: Backoff | None = None,
    sleep: Any = _instant_sleep,
) -> tuple[NotificationSubscriber, RecordingEmit, RecordingRefresh, RecordingEvict]:
    emit = emit or RecordingEmit()
    refresh = refresh or RecordingRefresh()
    evict = evict or RecordingEvict()
    sub = NotificationSubscriber(
        "e-1",
        open_stream=stream,
        resolve=lambda _env_id: ("10.0.0.1", "tok"),
        emit=emit,
        refresh=refresh,
        evict=evict,
        sleep=sleep,
        backoff=backoff,
    )
    return sub, emit, refresh, evict


async def _wait_for(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """Yield the event loop until predicate() is true, bounded by a real wall-clock
    deadline. Unlike a fixed tick budget, load/jitter can never cause a spurious failure;
    a genuinely stuck test fails fast at the timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"condition not met within {timeout:.1f}s")
        await asyncio.sleep(0)


# --- TS-01: subscriber dispatch --------------------------------------------------------


def test_notification_forward_emits_exactly_once_verbatim() -> None:
    async def scenario() -> None:
        stream = FakeStream(
            [[_frame('{"envId":"e-1","kind":"notification","message":"build green"}'), ""]]
        )
        sub, emit, _refresh, _evict = _subscriber(stream)
        # consume the single frame, then let the next dial hang on instant-sleep loop: cancel.
        task = asyncio.create_task(sub.run())
        await asyncio.sleep(0)
        # spin the loop until the emit lands
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert emit.calls == [("e-1", "build green")]

    asyncio.run(scenario())


def test_keepalive_and_invalid_frame_are_skipped_without_dropping_stream() -> None:
    async def scenario() -> None:
        stream = FakeStream(
            [
                [
                    ": keepalive",  # comment → ignored
                    "",
                    _frame("not json at all"),  # malformed → logged + skipped
                    "",
                    _frame('{"envId":"e-1","kind":"notification"}'),  # schema-valid but no msg
                    "",
                    _frame('{"envId":"e-1","kind":"notification","message":"ok"}'),
                    "",
                ]
            ]
        )
        sub, emit, _refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # only the final well-formed frame produced an emit; the stream was never dropped.
        assert emit.calls == [("e-1", "ok")]

    asyncio.run(scenario())


def test_a_message_less_notification_warns_and_produces_no_action() -> None:
    async def scenario() -> None:
        stream = FakeStream(
            [[_frame('{"envId":"e-1","kind":"notification"}'), ""]]  # message None
        )
        sub, emit, _refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        # the no-op frame is processed once the subscriber drains the first dial and re-dials.
        await _wait_for(lambda: len(stream.opened) >= 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert emit.calls == []

    asyncio.run(scenario())


def test_a_notification_holding_a_unicode_line_break_reaches_the_emit_whole() -> None:
    # The worker's JSON writes U+0085 raw; SSE ends a line at LF, so the frame is one data line —
    # even when it arrives cut across reads, the character's two UTF-8 bytes split.
    frame = 'data: {"envId":"e-1","kind":"notification","message":"Done\u0085 next."}\n\n'
    dials: list[str] = []

    async def pieces(body: bytes) -> AsyncIterator[bytes]:
        for start in range(0, len(body), 3):
            yield body[start : start + 3]

    def handler(request: httpx.Request) -> httpx.Response:
        dials.append(request.url.path)
        body = frame.encode() if len(dials) == 1 else b""
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=pieces(body)
        )

    async def scenario() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        emit = RecordingEmit()
        sub = NotificationSubscriber(
            "e-1",
            open_stream=open_worker_stream(client),
            resolve=lambda _env_id: ("10.0.0.1", "tok"),
            emit=emit,
            refresh=RecordingRefresh(),
            evict=RecordingEvict(),
            sleep=_instant_sleep,
        )
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await client.aclose()
        assert emit.calls == [("e-1", "Done\u0085 next.")]
        assert dials[0] == "/notifications"

    asyncio.run(scenario())


# --- TS-01: status-changed dispatch (CT-07) --------------------------------------------


def test_status_changed_forward_refreshes_without_emitting() -> None:
    async def scenario() -> None:
        # A payload-less status-changed poke (no message — the normal shape) must drive a refresh
        # (invalidate + re-pull + reconcile) and no emit. The subscriber also refreshes once on
        # connect (seed-on-connect), so two refresh calls land: the connect seed, then the poke.
        stream = FakeStream([[_frame('{"envId":"e-1","kind":"status-changed"}'), ""]])
        sub, emit, refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: len(refresh.calls) >= 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert refresh.calls == ["e-1", "e-1"]  # connect seed, then the poke
        assert emit.calls == []

    asyncio.run(scenario())


def test_status_changed_forward_logs_no_validation_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        stream = FakeStream([[_frame('{"envId":"e-1","kind":"status-changed"}'), ""]])
        sub, _emit, refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: len(refresh.calls) >= 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # The payload-less poke is normal: no missing-field / validation warning is logged.
        assert refresh.calls == ["e-1", "e-1"]  # connect seed, then the poke
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())


def test_interleaved_kinds_each_fire_only_their_own_sink() -> None:
    async def scenario() -> None:
        # A notification and a status-changed frame on one stream: each sink fires for exactly its
        # own kind, no cross-talk. refresh fires on connect (seed) AND on the status-changed poke
        # → two refresh calls; emit fires once, for its own kind.
        stream = FakeStream(
            [
                [
                    _frame('{"envId":"e-1","kind":"notification","message":"hi"}'),
                    "",
                    _frame('{"envId":"e-1","kind":"status-changed"}'),
                    "",
                ]
            ]
        )
        sub, emit, refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls) and len(refresh.calls) >= 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert emit.calls == [("e-1", "hi")]
        assert refresh.calls == ["e-1", "e-1"]  # connect seed, then the poke

    asyncio.run(scenario())


# --- TS-02: reconnect ------------------------------------------------------------------


def test_clean_drop_eof_reconnects_and_processes_next_frame() -> None:
    async def scenario() -> None:
        # dial 1: one frame then clean EOF; dial 2: a frame to prove re-establishment.
        stream = FakeStream(
            [
                [_frame('{"envId":"e-1","kind":"notification","message":"first"}'), ""],
                [_frame('{"envId":"e-1","kind":"notification","message":"second"}'), ""],
            ]
        )
        sub, emit, _refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: len(emit.calls) >= 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert len(stream.opened) >= 2  # re-dialed
        assert ("e-1", "first") in emit.calls
        assert ("e-1", "second") in emit.calls

    asyncio.run(scenario())


def test_stalled_half_open_read_timeout_reconnects() -> None:
    async def scenario() -> None:
        # dial 1: connects, then raises ReadTimeout mid-stream (stalled / missed keepalive);
        # dial 2: a frame proving re-establishment.
        stream = FakeStream(
            [
                [httpx.ReadTimeout("stalled")],
                [_frame('{"envId":"e-1","kind":"notification","message":"recovered"}'), ""],
            ]
        )
        sub, emit, _refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert len(stream.opened) >= 2  # the ReadTimeout triggered a re-dial
        assert emit.calls == [("e-1", "recovered")]

    asyncio.run(scenario())


def test_backoff_is_bounded_and_resets_on_successful_connect() -> None:
    async def scenario() -> None:
        delays: list[float] = []

        async def record_sleep(delay: float) -> None:
            delays.append(delay)

        # three consecutive connect failures, then a successful connect with a frame, then EOF.
        stream = FakeStream(
            [
                httpx.ConnectError("refused"),
                httpx.ConnectError("refused"),
                httpx.ConnectError("refused"),
                [_frame('{"envId":"e-1","kind":"notification","message":"up"}'), ""],
            ]
        )
        sub, emit, _refresh, _evict = _subscriber(
            stream, backoff=Backoff(base=0.5, cap=2.0), sleep=record_sleep
        )
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # the three failed dials double from base toward the cap: 0.5, 1.0, 2.0 (capped).
        assert delays[:3] == [0.5, 1.0, 2.0]
        # after the successful connect, backoff reset to base for the post-EOF re-dial.
        assert delays[3] == 0.5

    asyncio.run(scenario())


def test_cancellation_is_clean() -> None:
    async def scenario() -> None:
        # a stream that yields nothing and hangs in the backoff loop forever until cancelled.
        stream = FakeStream([httpx.ConnectError("refused")])
        sub, _emit, _refresh, _evict = _subscriber(stream)
        task = asyncio.create_task(sub.run())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()

    asyncio.run(scenario())


# --- TS-03: subscription manager lifecycle ---------------------------------------------


def _ready_pod(pod_ip: str = "10.0.0.7") -> LivePod:
    return LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip=pod_ip)


def _seed_running(
    metadata_store: MetadataStore, manager: NotificationSubscriptionManager, env_id: str
) -> None:
    """Seed an env as running: create-op metadata + a Ready pod with an IP in the cache, and
    a control Secret so resolve() succeeds."""
    write_env(metadata_store, env_id, f"pvginkel/{env_id}", op=EnvOp.create)
    manager._cache.set_pod(env_id, _ready_pod())
    core: FakeCoreV1 = manager._k8s.core_v1
    from kubecoder_controller import naming

    core.secrets[naming.control_secret_name(env_id)] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )


async def _settle(
    manager: NotificationSubscriptionManager | None = None, *, timeout: float = 5.0
) -> None:
    """Let scheduled reconciles run to completion, bounded by a real wall-clock deadline.
    Each reconcile hops off-thread (anyio.to_thread.run_sync) before mutating the task dict,
    so a fixed number of loop turns is not enough — and on_env_changed schedules the reconcile
    via call_soon_threadsafe, which needs a loop turn to even create the tracked task. Yield the
    loop so any queued _schedule_reconcile callback creates its tracked reconcile task, then drain
    the tracked reconcile tasks deterministically, repeating until no reconcile task remains."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        await asyncio.sleep(0)
        if manager is None or not manager._reconcile_tasks:
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise AssertionError("reconciles did not settle within timeout")
        try:
            await asyncio.wait_for(
                asyncio.gather(*list(manager._reconcile_tasks), return_exceptions=True),
                timeout=remaining,
            )
        except TimeoutError as exc:
            raise AssertionError("reconciles did not settle within timeout") from exc


def test_startup_dials_every_already_running_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    async def scenario() -> None:
        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        _seed_running(metadata_store, manager, "e-a")
        _seed_running(metadata_store, manager, "e-b")

        await manager.start()
        await _settle(manager)
        assert len(manager._tasks) == 2
        assert set(manager._tasks) == {"e-a", "e-b"}
        await manager.stop()

    asyncio.run(scenario())


def test_env_leaving_running_tears_down_its_task(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-01 (CT-05): an env that leaves running (pod gone via the watch) has its subscriber
    # task dropped AND its worker-status cache entry popped (chokepoint A) — the single chokepoint
    # that covers stop/kill/delete/reset-stop/crash-pod-gone.
    async def scenario() -> None:
        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        _seed_running(metadata_store, manager, "e-c")
        ctx.worker_status_cache.set("e-c", _worker_status("e-c"))  # a live cache entry
        await manager.start()
        await _settle(manager)
        assert "e-c" in manager._tasks

        # env leaves running: pod gone from the cache.
        manager._cache.set_pod("e-c", None)
        manager.on_env_changed("e-c")
        await _settle(manager)
        assert "e-c" not in manager._tasks
        assert ctx.worker_status_cache.get("e-c") is None  # evicted by _drop (chokepoint A)
        await manager.stop()

    asyncio.run(scenario())


def test_drop_evicts_even_when_no_task_present(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-02 (CT-05): an env with a cache entry that never had an established subscriber task
    # is still evicted when the watch reports it not-running — the pop in _drop is unconditional.
    async def scenario() -> None:
        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        await manager.start()
        await _settle(manager)
        # A cache entry exists but no task and no running pod (the env is not running).
        write_env(metadata_store, "e-notask", "pvginkel/e-notask", op=EnvOp.stop)
        ctx.worker_status_cache.set("e-notask", _worker_status("e-notask"))
        assert "e-notask" not in manager._tasks

        manager.on_env_changed("e-notask")  # watch reports it (not running)
        await _settle(manager)
        assert "e-notask" not in manager._tasks
        assert ctx.worker_status_cache.get("e-notask") is None  # evicted regardless of a task
        await manager.stop()

    asyncio.run(scenario())


def test_env_entering_running_spins_up_one_idempotent_task(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    async def scenario() -> None:
        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        await manager.start()
        await _settle(manager)
        assert manager._tasks == {}

        _seed_running(metadata_store, manager, "e-d")
        manager.on_env_changed("e-d")
        await _settle(manager)
        assert set(manager._tasks) == {"e-d"}
        first = manager._tasks["e-d"]

        # a duplicate on_env_changed for the same running env is idempotent — still one task.
        manager.on_env_changed("e-d")
        await _settle(manager)
        assert set(manager._tasks) == {"e-d"}
        assert manager._tasks["e-d"] is first
        await manager.stop()

    asyncio.run(scenario())


def test_stop_cancels_and_joins_all_within_bound(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    async def scenario() -> None:
        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        _seed_running(metadata_store, manager, "e-e")
        _seed_running(metadata_store, manager, "e-f")
        await manager.start()
        await _settle(manager)
        tasks = list(manager._tasks.values())
        assert len(tasks) == 2

        await manager.stop()
        assert manager._tasks == {}
        assert all(t.done() for t in tasks)

    asyncio.run(scenario())


def test_composed_on_change_calls_both_reconciler_and_manager(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The watch's single on_change is composed (build_context / make_context) so BOTH the
    # reconciler (the projection → the state streams) and the manager (start/stop SSE task) fire
    # from the one hook — the composition does not drop the existing reconciler wiring. Drive the
    # REAL combinator the context wired (ctx.watch._on_change) and observe both side effects.
    async def scenario() -> None:
        from kubecoder_contracts import EnvStatus

        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        fleet = RecordingFleetHub(metadata_store.root)
        ctx = make_context(
            config, settings, metadata_store, notifications_stream=stream, fleet_hub=fleet
        )
        manager = ctx.notifications
        await manager.start()
        await _settle(manager)

        _seed_running(metadata_store, manager, "e-g")
        ctx.watch._on_change("e-g")  # the composed callback, not the manager directly
        await _settle(manager)

        # manager side effect: a subscriber task now exists for the running env.
        assert "e-g" in manager._tasks
        # reconciler side effect: it re-derived the env and published it onto the fleet stream.
        assert [(e.env_id, e.status) for e in fleet.published] == [("e-g", EnvStatus.running)]
        await manager.stop()

    asyncio.run(scenario())


def test_reconcile_predicate_runs_off_thread_and_does_not_block_the_loop(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # C-1: the running-predicate disk read must run off-thread, so while a reconcile is in
    # flight a concurrent loop coroutine still makes progress (the loop is not blocked).
    async def scenario() -> None:
        import threading

        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        _seed_running(metadata_store, manager, "e-h")
        await manager.start()
        await _settle(manager)

        released = threading.Event()
        entered = threading.Event()
        real_is_running = manager._is_running

        def blocking_is_running(env_id: str) -> bool:
            entered.set()
            # Block the worker thread (NOT the loop) until the loop coroutine signals it ran.
            assert released.wait(timeout=5.0)
            return real_is_running(env_id)

        manager._is_running = blocking_is_running  # type: ignore[method-assign]

        manager.on_env_changed("e-h")

        # While _is_running is blocked off-thread, a concurrent loop coroutine must still run.
        await _wait_for(lambda: entered.is_set())
        assert entered.is_set()
        # The blocking predicate is parked off-thread; the loop coroutine above ran to here,
        # proving the loop was free while the reconcile was in flight.
        released.set()
        await _settle(manager)
        assert "e-h" in manager._tasks
        await manager.stop()

    asyncio.run(scenario())


def test_stop_join_timeout_is_logged_and_returns_within_bound(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # M-4: a subscriber task that swallows CancelledError must trip the bounded join timeout,
    # which logs a warning and returns. Use a tiny injected bound so the test stays fast.
    async def scenario() -> None:
        from kubecoder_controller import notifications as notifications_module

        monkeypatch.setattr(notifications_module, "STOP_JOIN_TIMEOUT_SECONDS", 0.05)

        stream = FakeStream([httpx.ConnectError("hold")] * 10)
        ctx = make_context(config, settings, metadata_store, notifications_stream=stream)
        manager = ctx.notifications
        await manager.start()
        await _settle(manager)

        async def stubborn_subscriber() -> None:
            # Swallow the FIRST cancellation (stop()'s direct task.cancel()) and keep running
            # past the join bound, so the bounded wait_for must time out. Honour a later cancel
            # (the one wait_for issues after it times out) so the loop still closes cleanly.
            swallowed = False
            while True:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    if swallowed:
                        raise
                    swallowed = True
                    continue

        stubborn = asyncio.create_task(stubborn_subscriber())
        await asyncio.sleep(0)
        manager._tasks["e-stuck"] = stubborn

        loop = asyncio.get_running_loop()
        start = loop.time()
        # The join bound is 0.05s; the stubborn task swallows the first cancel so the bounded
        # wait_for trips its TimeoutError → warning → return.
        await manager.stop()
        elapsed = loop.time() - start

        # The bounded wait returned (did not hang on the stubborn task) shortly after the bound.
        assert elapsed < 1.0
        assert manager._tasks == {}
        # The stubborn task accepted the post-timeout cancel, so it is fully torn down.
        assert stubborn.cancelled()

    asyncio.run(scenario())


class _ClosingLoop:
    """A loop that closes in the window between the guard's check and its call."""

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, *_args: Any) -> None:
        raise RuntimeError("Event loop is closed")


def test_a_change_arriving_after_the_loop_closed_is_a_no_op(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 094 (R4): the watch threads outlive WatchLoop.stop() — one parked in the retry backoff
    # replays on_change after it — so a change can reach the manager once the lifespan's loop is
    # gone. Nothing left to hop onto is a no-op, not an "Event loop is closed" traceback.
    manager = make_context(config, settings, metadata_store).notifications

    async def scenario() -> None:
        await manager.start()  # captures the loop that asyncio.run then closes

    asyncio.run(scenario())
    assert manager._loop.is_closed()

    manager.on_env_changed("e-late")  # the watch thread, after the fact

    assert manager._reconcile_tasks == set()


def test_a_change_racing_the_close_is_a_no_op(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same case one instant earlier: the loop is another thread's object, so it can close
    # between the guard's check and the call, and call_soon_threadsafe raises rather than
    # returning. The watch thread must survive that too.
    manager = make_context(config, settings, metadata_store).notifications
    manager._loop = _ClosingLoop()  # type: ignore[assignment]

    manager.on_env_changed("e-racy")

    assert manager._reconcile_tasks == set()


# --- TS-04: SSE stream-down eviction (chokepoint B) ------------------------------------


def test_sse_stream_down_evicts_cache_entry() -> None:
    # TS-04-03 (CT-05): when the SSE stream drops (clean EOF / ReadTimeout / HTTP error) the
    # subscriber evicts the env's worker-status entry before its backoff sleep (chokepoint B),
    # even though the pod may still exist; a successful reconnect re-seeds via the connect hook.
    for drop in ([_EOF], [httpx.ReadTimeout("stalled")], [httpx.ConnectError("refused")]):

        async def scenario(drop=drop) -> None:
            # dial 1 establishes then drops per `drop`; dial 2 hangs so the test can observe the
            # eviction recorded by dial 1's failure path.
            stream = FakeStream([drop, httpx.ConnectError("hold")])
            evict = RecordingEvict()
            sub, _emit, _refresh, _evict = _subscriber(stream, evict=evict)
            task = asyncio.create_task(sub.run())
            await _wait_for(lambda: bool(evict.calls))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert "e-1" in evict.calls  # the dropped stream evicted the entry

        asyncio.run(scenario())


# --- TS-03: the refresh sink (resolve → pull → set/pop → reconcile) ---------------------


def _manager_for_refresh(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    worker_client: Any,
    core_v1: FakeCoreV1 | None = None,
) -> tuple[NotificationSubscriptionManager, RecordingReconcile]:
    """A manager wired for direct `_refresh` testing: the real resolve/cache plumbing from
    make_context, but with an injected worker_client double and a recording reconcile."""
    ctx = make_context(config, settings, metadata_store, core_v1=core_v1)
    manager = ctx.notifications
    reconcile = RecordingReconcile()
    manager._worker_client = worker_client
    manager._reconcile = reconcile
    return manager, reconcile


def test_status_changed_poke_invalidates_pulls_and_reconciles(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-03-01 (CT-03): refresh resolves the target, pulls /status exactly once, sets the cache to
    # the pulled status, and reconciles once for the env.
    async def scenario() -> None:
        status = _worker_status("e-r")
        worker_client = FakeWorkerClient(status=status)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-r")

        await manager._refresh("e-r")

        assert len(worker_client.calls) == 1  # exactly one /status pull
        assert manager._worker_status_cache.get("e-r") is status  # cache set to the pulled status
        assert reconcile.calls == ["e-r"]  # reconciled once

    asyncio.run(scenario())


def test_seed_on_connect_pulls_and_reconciles(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-03-02 (CT-04): the connect hook calls refresh, which pulls /status (seeding the cache)
    # and reconciles — before any status-changed frame. Driven through a real subscriber whose
    # stream establishes (one comment line, no frames) then hangs on the second dial.
    async def scenario() -> None:
        status = _worker_status("e-1")
        worker_client = FakeWorkerClient(status=status)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-1")

        stream = FakeStream([[": keepalive"], httpx.ConnectError("hold")])
        sub = NotificationSubscriber(
            "e-1",
            open_stream=stream,
            resolve=manager._resolve,
            emit=RecordingEmit(),
            refresh=manager._refresh,
            evict=manager._evict,
            sleep=_instant_sleep,
        )
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(reconcile.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert worker_client.calls  # the connect seed pulled /status
        assert manager._worker_status_cache.get("e-1") is status
        assert reconcile.calls[0] == "e-1"  # reconciled on connect, before any frame

    asyncio.run(scenario())


def test_a_failed_pull_leaves_the_workers_registry_answering(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The eviction an unreachable worker causes is the WHOLE transition: the entry goes, and the
    # env's list is the worker's own registry off the share — which this path never touches, so
    # nothing here can lose it.
    async def scenario() -> None:
        worker_client = FakeWorkerClient(
            status=_worker_status("e-linger-2", sessions=[session_view("batch-1")])
        )
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-linger-2")
        write_session_registry(metadata_store, "e-linger-2", [session_entry("claude")])
        await manager._refresh("e-linger-2")
        assert [s.name for s in manager._store.sessions("e-linger-2")] == ["batch-1"]

        manager._worker_client = FakeWorkerClient(raises=WorkerUnreachable("pod gone"))
        await manager._refresh("e-linger-2")

        assert manager._worker_status_cache.get("e-linger-2") is None
        assert [s.name for s in manager._store.sessions("e-linger-2")] == ["claude"]

    asyncio.run(scenario())


def _worker_status_validation_error() -> ValidationError:
    # A real pydantic ValidationError: a well-formed-but-wrong-shape /status body (an empty
    # object is missing every required WorkerStatus field) fails model_validate. Distinct from a
    # non-JSON body (json.JSONDecodeError); both subclass ValueError, both in the refresh catch set.
    try:
        WorkerStatus.model_validate({})
    except ValidationError as exc:
        return exc
    raise AssertionError("expected WorkerStatus.model_validate({}) to raise")


@pytest.mark.parametrize(
    "failure",
    [
        WorkerUnreachable("connect refused"),  # transport
        httpx.ConnectError("refused"),  # httpx transport
        # a non-JSON 2xx body → json.JSONDecodeError, which subclasses ValueError
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        # a well-formed-but-wrong-shape 2xx body → a real pydantic ValidationError
        _worker_status_validation_error(),
    ],
)
def test_pull_failure_evicts_for_transport_and_malformed_body(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    failure: BaseException,
) -> None:
    # TS-03-03 (CT-03): a failed /status pull — transport (WorkerUnreachable/httpx), a non-JSON
    # 2xx body (json.JSONDecodeError ⊂ ValueError from resp.json()), AND a well-formed-but-wrong-
    # shape body (a real pydantic ValidationError from model_validate) — pops the seeded entry (no
    # stale data survives), raises nothing, and the subscriber keeps running (the next frame is
    # still processed). Each member of the refresh catch set (WorkerUnreachable, httpx.HTTPError,
    # ValidationError, ValueError) is exercised here, not just transport.
    async def scenario() -> None:
        worker_client = FakeWorkerClient(raises=failure)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-1")
        manager._worker_status_cache.set("e-1", _worker_status("e-1"))  # a stale prior entry

        await manager._refresh("e-1")  # must not raise

        assert worker_client.calls  # a pull was attempted
        assert manager._worker_status_cache.get("e-1") is None  # evicted — no stale data survives
        assert reconcile.calls == []  # a failed pull does not reconcile

        # The subscriber keeps running: a fresh frame after the failure is still processed.
        stream = FakeStream(
            [[_frame('{"envId":"e-1","kind":"notification","message":"after"}'), ""]]
        )
        emit = RecordingEmit()
        sub = NotificationSubscriber(
            "e-1",
            open_stream=stream,
            resolve=lambda _e: ("10.0.0.1", "tok"),
            emit=emit,
            refresh=manager._refresh,  # the same failing refresh on connect
            evict=manager._evict,
            sleep=_instant_sleep,
        )
        task = asyncio.create_task(sub.run())
        await _wait_for(lambda: bool(emit.calls))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert emit.calls == [("e-1", "after")]  # subscriber survived the failed pull

    asyncio.run(scenario())


# --- slice 243: the env's last activity on its record -----------------------------------

RECORDED = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)


def _recorded(metadata_store: MetadataStore, env_id: str) -> datetime | None:
    meta = metadata_store.read(env_id)
    assert meta is not None
    return meta.last_env_activity


@pytest.mark.parametrize(
    "last_used_at",
    [None, RECORDED - timedelta(hours=1), RECORDED],
    ids=["none-seen", "older", "equal"],
)
def test_a_pull_that_does_not_move_the_last_activity_writes_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    last_used_at: datetime | None,
) -> None:
    # The value only moves forward, and the record is written only when it moves: a fresh pod
    # reports what its sessions' messages carry, often older than what an earlier pod's window
    # put on record, and its pull must neither move the value back nor rewrite the record.
    async def scenario() -> None:
        status = _worker_status(
            "e-nowrite", sessions=[session_view("claude")], last_used_at=last_used_at
        )
        worker_client = FakeWorkerClient(status=status)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-nowrite")
        metadata_store.record_activity("e-nowrite", RECORDED)
        before = metadata_store.metadata_path("e-nowrite").read_bytes()
        pushed: list[str] = []

        async def push(env_id: str) -> None:
            pushed.append(env_id)

        manager._push_ssh_identity = push

        await manager._refresh("e-nowrite")

        assert manager._worker_status_cache.get("e-nowrite") is status
        assert reconcile.calls == ["e-nowrite"]
        assert pushed == ["e-nowrite"]
        assert metadata_store.metadata_path("e-nowrite").read_bytes() == before

    asyncio.run(scenario())


def test_a_pull_folds_the_workers_last_use_into_the_record_before_it_reconciles(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Every pull folds the worker's newest instant of use in, whether or not the env is in use
    # right now, and it lands before the reconcile: the reconcile reads the record the pull moved.
    async def scenario() -> None:
        newer = RECORDED + timedelta(minutes=5)
        worker_client = FakeWorkerClient(status=_worker_status("e-fold", last_used_at=newer))
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-fold")
        metadata_store.record_activity("e-fold", RECORDED)
        seen_at_reconcile: list[datetime | None] = []
        manager._reconcile = lambda env_id: seen_at_reconcile.append(
            _recorded(metadata_store, env_id)
        )

        await manager._refresh("e-fold")

        assert seen_at_reconcile == [newer]
        assert _recorded(metadata_store, "e-fold") == newer

    asyncio.run(scenario())


def test_a_share_refusing_the_activity_write_leaves_the_refresh_whole(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The refresh never raises. A full or read-only share costs the one instant it could not
    # record, loudly, and the cache, the reconcile and the identity push all still happen.
    async def scenario() -> None:
        status = _worker_status("e-ro", last_used_at=RECORDED)
        worker_client = FakeWorkerClient(status=status)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-ro")
        pushed: list[str] = []

        async def push(env_id: str) -> None:
            pushed.append(env_id)

        def refuse(_env_id: str, _at: datetime) -> bool:
            raise OSError(30, "Read-only file system")

        manager._push_ssh_identity = push
        monkeypatch.setattr(metadata_store, "record_activity", refuse)

        with caplog.at_level(logging.ERROR, logger="kubecoder_controller.notifications"):
            await manager._refresh("e-ro")

        assert manager._worker_status_cache.get("e-ro") is status
        assert reconcile.calls == ["e-ro"]
        assert pushed == ["e-ro"]
        assert "could not record its last activity" in caplog.text
        assert _recorded(metadata_store, "e-ro") is None

    asyncio.run(scenario())


async def _evict_by_failed_pull(manager: NotificationSubscriptionManager, env_id: str) -> None:
    manager._worker_client = FakeWorkerClient(raises=WorkerUnreachable("pod gone"))
    await manager._refresh(env_id)


async def _evict_by_unresolvable_env(manager: NotificationSubscriptionManager, env_id: str) -> None:
    manager._cache.set_pod(env_id, None)
    await manager._refresh(env_id)


async def _evict_by_leaving_running(manager: NotificationSubscriptionManager, env_id: str) -> None:
    await manager._drop(env_id)


async def _evict_by_dropped_stream(manager: NotificationSubscriptionManager, env_id: str) -> None:
    # Dial 1 establishes and then stalls; the re-dial after its eviction is the witness that the
    # eviction (and any write it takes) finished first.
    stream = FakeStream([[httpx.ReadTimeout("stalled")], httpx.ConnectError("hold")])
    sub = NotificationSubscriber(
        env_id,
        open_stream=stream,
        resolve=lambda _e: ("10.0.0.1", "tok"),
        emit=RecordingEmit(),
        refresh=RecordingRefresh(),
        evict=manager._evict,
        sleep=_instant_sleep,
    )
    task = asyncio.create_task(sub.run())
    await _wait_for(lambda: len(stream.opened) >= 2)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _evict_by_controller_shutdown(
    manager: NotificationSubscriptionManager, env_id: str
) -> None:
    await manager.stop()


EVICTIONS: dict[str, Callable[[NotificationSubscriptionManager, str], Awaitable[None]]] = {
    "failed-pull": _evict_by_failed_pull,
    "unresolvable": _evict_by_unresolvable_env,
    "left-running": _evict_by_leaving_running,
    "dropped-stream": _evict_by_dropped_stream,
    "shutdown": _evict_by_controller_shutdown,
}


@pytest.mark.parametrize("site", sorted(EVICTIONS))
def test_an_env_in_use_when_its_status_is_evicted_records_that_moment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, site: str
) -> None:
    # Every site the controller lets go of a live status at, it lets go of the env's use with it:
    # an entry that said "in use" records the eviction's own moment, newer than anything the
    # worker had reported — the use ran at least that long. The env has just gone out of use, so
    # the eviction reconciles it once, after the write: no site reconciles on its own afterwards.
    async def scenario() -> None:
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=FakeWorkerClient()
        )
        _seed_running(metadata_store, manager, "e-use")
        metadata_store.record_activity("e-use", RECORDED)
        manager._worker_status_cache.set(
            "e-use", _worker_status("e-use", in_use=True, last_used_at=RECORDED)
        )
        seen_at_reconcile: list[datetime | None] = []
        manager._reconcile = lambda env_id: seen_at_reconcile.append(
            _recorded(metadata_store, env_id)
        )
        before = datetime.now(UTC)

        await EVICTIONS[site](manager, "e-use")

        assert manager._worker_status_cache.get("e-use") is None
        recorded = _recorded(metadata_store, "e-use")
        assert recorded is not None and before <= recorded <= datetime.now(UTC)
        assert seen_at_reconcile == [recorded]

    asyncio.run(scenario())


@pytest.mark.parametrize("site", sorted(EVICTIONS))
def test_an_env_out_of_use_when_its_status_is_evicted_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, site: str
) -> None:
    # The other half of the rule, and what keeps a restart from reading as use: losing sight of
    # an env nobody was using moves nothing and writes nothing — and, its use unchanged, the
    # eviction reconciles nothing either.
    async def scenario() -> None:
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=FakeWorkerClient()
        )
        _seed_running(metadata_store, manager, "e-idle")
        metadata_store.record_activity("e-idle", RECORDED)
        manager._worker_status_cache.set(
            "e-idle", _worker_status("e-idle", in_use=False, last_used_at=RECORDED)
        )
        before = metadata_store.metadata_path("e-idle").read_bytes()

        await EVICTIONS[site](manager, "e-idle")

        assert manager._worker_status_cache.get("e-idle") is None
        assert metadata_store.metadata_path("e-idle").read_bytes() == before
        assert reconcile.calls == []

    asyncio.run(scenario())


def test_a_refused_eviction_write_still_takes_the_env_out_of_use(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The projection leaves "in use" with the cache entry, not with the write: a share that refuses
    # the eviction's instant still gets the reconcile that publishes the env out of use.
    async def scenario() -> None:
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=FakeWorkerClient()
        )
        _seed_running(metadata_store, manager, "e-ro")
        manager._worker_status_cache.set("e-ro", _worker_status("e-ro", in_use=True))

        def refuse(_env_id: str, _at: datetime) -> bool:
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(metadata_store, "record_activity", refuse)

        await manager._drop("e-ro")

        assert reconcile.calls == ["e-ro"]

    asyncio.run(scenario())


def test_a_reconcile_raising_at_an_in_use_stream_drop_leaves_the_subscriber_running(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The subscriber evicts after its own failure handling, so the eviction's reconcile is the one
    # call that could end the task. A reconcile that raises there is logged, and the subscriber
    # re-dials as it would after any drop.
    async def scenario() -> None:
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=FakeWorkerClient()
        )
        _seed_running(metadata_store, manager, "e-boom")
        manager._worker_status_cache.set("e-boom", _worker_status("e-boom", in_use=True))

        def boom(_env_id: str) -> None:
            raise OSError(5, "Input/output error")

        manager._reconcile = boom
        with caplog.at_level(logging.ERROR, logger="kubecoder_controller.notifications"):
            await _evict_by_dropped_stream(manager, "e-boom")

        assert "the reconcile after an in-use eviction raised" in caplog.text

    asyncio.run(scenario())


def test_an_eviction_takes_an_env_out_of_use_on_the_fleet_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole path through the composed controller: an env in use reads "now" on the stream, and
    # the eviction that lets go of its status pushes the frame that takes it out of use, carrying
    # the moment the eviction recorded.
    async def scenario() -> None:
        fleet = RecordingFleetHub(metadata_store.root)
        ctx = make_context(config, settings, metadata_store, fleet_hub=fleet)
        manager = ctx.notifications
        _seed_running(metadata_store, manager, "e-out")
        manager._worker_status_cache.set("e-out", _worker_status("e-out", in_use=True))
        manager._reconcile("e-out")  # the wired reconciler's own reconcile
        in_use = fleet.published[-1].last_env_activity
        fleet.published.clear()

        await manager._drop("e-out")

        recorded = _recorded(metadata_store, "e-out")
        assert in_use is not None and recorded is not None and in_use <= recorded
        assert [e.last_env_activity for e in fleet.published] == [recorded]

    asyncio.run(scenario())


def test_a_restart_of_an_env_out_of_use_leaves_its_last_activity_where_use_put_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole restart, end to end: the old pod's stream drops with the env out of use, and the
    # new pod's first pull reports only what its sessions' messages carry (here: nothing). The
    # record still holds the instant real use put there.
    async def scenario() -> None:
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=FakeWorkerClient()
        )
        _seed_running(metadata_store, manager, "e-rs")
        manager._worker_status_cache.set(
            "e-rs", _worker_status("e-rs", in_use=False, last_used_at=RECORDED)
        )
        metadata_store.record_activity("e-rs", RECORDED)

        await manager._drop("e-rs")
        manager._worker_client = FakeWorkerClient(status=_worker_status("e-rs"))
        await manager._refresh("e-rs")

        assert _recorded(metadata_store, "e-rs") == RECORDED

    asyncio.run(scenario())


def test_resolve_none_evicts_without_pull(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-03-04 (CT-03): when resolve returns None (pod IP / token not yet available) refresh pops
    # the entry, attempts no /status pull, and does not raise.
    async def scenario() -> None:
        worker_client = FakeWorkerClient(status=_worker_status("e-1"))
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        # No running pod / Secret seeded → _resolve returns None.
        write_env(metadata_store, "e-1", "pvginkel/e-1", op=EnvOp.create)
        manager._worker_status_cache.set("e-1", _worker_status("e-1"))  # a stale entry to evict

        await manager._refresh("e-1")  # must not raise

        assert worker_client.calls == []  # no pull attempted
        assert manager._worker_status_cache.get("e-1") is None  # evicted
        assert reconcile.calls == []

    asyncio.run(scenario())


def test_unreadable_control_secret_evicts_without_pull(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-03-04 (CT-03): a control-Secret read that FAILS (non-404) resolves to None like any other
    # not-yet-resolvable env — evict, no pull, no raise. _refresh documents "never raises" yet
    # resolves OUTSIDE its own try, so only the reader being fail-closed holds that up.
    async def scenario() -> None:
        core = UnreadableSecretCoreV1()
        worker_client = FakeWorkerClient(status=_worker_status("e-1"))
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client, core_v1=core
        )
        _seed_running(metadata_store, manager, "e-1")  # running pod + Secret, but the read fails
        manager._worker_status_cache.set("e-1", _worker_status("e-1"))  # a stale entry to evict

        await manager._refresh("e-1")  # must not raise

        assert core.secret_reads == ["e-1-control"]  # the read WAS attempted, then failed closed
        assert worker_client.calls == []  # no pull attempted
        assert manager._worker_status_cache.get("e-1") is None  # evicted
        assert reconcile.calls == []

    asyncio.run(scenario())


def test_final_setup_status_pulls_and_reconciles_without_a_second_worker_call(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 164 CT-P5-01: a status the worker marked final is cached and reconciled exactly like a
    # non-final one — the controller tells the worker nothing back. FakeWorkerClient serves only
    # get_status, so a resurrected acknowledgement reds this as an AttributeError.
    async def scenario() -> None:
        status = _worker_status("e-f", setup_final=True)
        worker_client = FakeWorkerClient(status=status)
        manager, reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-f")

        await manager._refresh("e-f")

        assert len(worker_client.calls) == 1  # the /status pull, and nothing else
        assert manager._worker_status_cache.get("e-f") is status
        assert reconcile.calls == ["e-f"]

    asyncio.run(scenario())


def test_refresh_hands_both_pushes_the_freshly_seeded_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 170 — the pod-start half of the SSH host-identity push rides this refresh, and the HTTPS
    # certificate's beside it. Each sink is called with the env-id AFTER the pulled status is in
    # the cache, which is the entry it reads to decide whether the worker still waits.
    async def scenario() -> None:
        status = _worker_status("e-i")
        worker_client = FakeWorkerClient(status=status)
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-i")
        seen: list[tuple[str, Any]] = []

        async def push(env_id: str) -> None:
            seen.append((env_id, manager._worker_status_cache.get(env_id)))

        manager._push_ssh_identity = push
        manager._push_https_certificate = push

        await manager._refresh("e-i")

        assert seen == [("e-i", status)] * 2

    asyncio.run(scenario())


def test_refresh_pushes_neither_when_the_status_pull_failed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A failed pull evicts the entry, so there is no status to decide on — the push waits for the
    # renewal tick rather than acting on a cache the refresh just cleared.
    async def scenario() -> None:
        worker_client = FakeWorkerClient(raises=WorkerUnreachable("connect refused"))
        manager, _reconcile = _manager_for_refresh(
            config, settings, metadata_store, worker_client=worker_client
        )
        _seed_running(metadata_store, manager, "e-i")
        seen: list[str] = []

        async def push(env_id: str) -> None:
            seen.append(env_id)

        manager._push_ssh_identity = push
        manager._push_https_certificate = push

        await manager._refresh("e-i")

        assert seen == []

    asyncio.run(scenario())
