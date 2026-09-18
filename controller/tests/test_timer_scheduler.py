"""The timer scheduler (slice 227): a due timer runs as a headless session in the first available
environment of its project.

The worker is faked at the session service's seam, as ``test_sessions.py`` fakes it: a
``WorkerClient`` stand-in and a scripted response-stream source under a real ``SessionService``, so
the run's in-process drive goes through the same pre-flight (env status, pod IP, control token) a
surface-① call does. Which occurrence is due is ``test_timers.py``'s.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CreateEnvironmentTimerRequest,
    EnvMode,
    HeadlessCreateRequest,
    HeadlessStatus,
    SessionListResponse,
    SessionMode,
    SessionView,
    StatusSnapshot,
    Timer,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerJudgedEnvironment,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext, build_context
from kubecoder_controller.env_gate import JobKind
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.sessions import SessionService
from kubecoder_controller.timer_scheduler import (
    CLAMP_MARK,
    RESULT_LIMIT_BYTES,
    TimerLoop,
    TimerScheduler,
    clamp_result,
)
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    FakeCoreV1,
    make_context,
    parked_watch,
    seed_worker_status,
    session_view,
    write_env,
)

REPO = "pvginkel/KubeCoder"
OTHER_REPO = "netide/Thing"
TOKEN = "control-token"

# 10:00 in Amsterdam (CEST, +02:00), the sample deployment's zone.
NOW = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
AT = NOW + timedelta(minutes=5)

ALPHA = "pvginkel-kubecoder-000002"
BETA = "pvginkel-kubecoder-000001"
FOREIGN = "netide-thing-000004"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Gate:
    """A point in a scripted response stream that holds until the test opens it."""

    def __init__(self) -> None:
        self.event = asyncio.Event()

    def open(self) -> None:
        self.event.set()


HANG = object()  # a stream item that never yields: the turn never resolves

Body = Sequence[Any]  # bytes | Exception | Gate | HANG, in stream order


def result_frame(
    text: str | None = "done", *, is_error: bool = False, interrupted: bool = False
) -> bytes:
    payload: dict[str, Any] = {"turn": 1}
    if text is not None:
        payload["result"] = text
    if is_error:
        payload["isError"] = True
    if interrupted:
        payload["interrupted"] = True
    return f"event: result\ndata: {json.dumps(payload)}\n\n".encode()


def log_frame(line: str, offset: int) -> bytes:
    return f"event: log\ndata: {json.dumps({'line': line, 'offset': offset})}\n\n".encode()


class FakeWorker:
    """The surface-③ session calls of every env's worker, keyed back to the env by pod IP."""

    def __init__(self) -> None:
        self.envs: dict[str, str] = {}  # pod IP → env id
        self.sessions: dict[str, list[SessionView]] = {}  # env id → the live list
        self.unreachable: set[str] = set()  # env ids whose worker does not answer
        self.fail_on: set[str] = set()  # ops that answer unreachable
        self.calls: list[tuple[str, str, str | None]] = []  # (op, env id, session name)
        self.created: list[tuple[str, HeadlessCreateRequest | None]] = []
        self.sent: list[tuple[str, str, str]] = []  # (env id, session name, message)

    def _do(self, op: str, pod_ip: str, name: str | None) -> str:
        env_id = self.envs[pod_ip]
        self.calls.append((op, env_id, name))
        if env_id in self.unreachable or op in self.fail_on:
            raise WorkerUnreachable("connection refused")
        return env_id

    def ops(self, env_id: str) -> list[str]:
        return [op for op, env, _name in self.calls if env == env_id]

    async def list_sessions(self, pod_ip: str, _token: str) -> SessionListResponse:
        env_id = self._do("list", pod_ip, None)
        return SessionListResponse(sessions=self.sessions.get(env_id, []))

    async def create_headless(
        self, pod_ip: str, _token: str, request: HeadlessCreateRequest | None
    ) -> StatusSnapshot:
        env_id = self._do("create", pod_ip, None)
        self.created.append((env_id, request))
        name = f"claude-{len(self.created)}"
        return StatusSnapshot(
            name=name,
            title=name,
            mode=SessionMode.headless,
            cwd="KubeCoder",
            last_activity_at=NOW,
            status=HeadlessStatus.idle,
        )

    async def send_headless(self, pod_ip: str, _token: str, name: str, message: str) -> None:
        env_id = self._do("send", pod_ip, name)
        self.sent.append((env_id, name, message))

    async def interrupt_headless(self, pod_ip: str, _token: str, name: str) -> None:
        self._do("interrupt", pod_ip, name)

    async def stop_session(self, pod_ip: str, _token: str, name: str) -> None:
        self._do("stop", pod_ip, name)


class _Upstream:
    status_code = 200

    def __init__(self, body: Body) -> None:
        self._body = body

    async def __aenter__(self) -> _Upstream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        for item in self._body:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, Gate):
                await item.event.wait()
                continue
            if item is HANG:
                await asyncio.Event().wait()
            yield item

    async def aread(self) -> bytes:
        return b""


class FakeStreams:
    """The response-stream source: each open takes the next scripted body, then ``default``."""

    def __init__(self) -> None:
        self.script: list[Body] = []
        self.default: Body = [result_frame()]
        self.opened: list[tuple[str, int | None, int | None]] = []  # (name, waitMs, offset)

    def __call__(
        self, _pod_ip: str, _token: str, name: str, wait_ms: int | None, offset: int | None
    ) -> _Upstream:
        self.opened.append((name, wait_ms, offset))
        return _Upstream(self.script.pop(0) if self.script else self.default)


@dataclass
class Harness:
    context: ControllerContext
    core: FakeCoreV1
    clock: Clock
    worker: FakeWorker
    streams: FakeStreams
    scheduler: TimerScheduler
    ips: list[str] = field(default_factory=list)

    def add_env(
        self,
        env_id: str,
        *,
        repo: str = REPO,
        name: str | None = None,
        running: bool = True,
        mode: EnvMode = EnvMode.normal,
        sessions: Sequence[SessionView] = (),
    ) -> None:
        meta = self.context.metadata_store
        write_env(meta, env_id, repo, op=EnvOp.start if running else EnvOp.stop)
        refusal = "the manifest does not parse" if mode is EnvMode.recovery else None
        meta.write(
            meta.read(env_id).model_copy(
                update={"name": name, "mode": mode, "recovery_refusal": refusal}
            )
        )
        if not running:
            return
        pod_ip = f"10.0.0.{len(self.ips) + 1}"
        self.ips.append(pod_ip)
        self.context.cache.set_pod(
            env_id, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip)
        )
        self.core.secrets[f"{env_id}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(TOKEN.encode()).decode()}
        )
        self.worker.envs[pod_ip] = env_id
        self.worker.sessions[env_id] = list(sessions)

    def create(self, *, repo: str = REPO, **fields: Any) -> Timer:
        values: dict[str, Any] = {"title": "Nightly triage", "prompt": "Triage the board."}
        values.update(fields)
        if "cron" not in values:
            values.setdefault("at", AT)
        return self.context.timers.create(repo, CreateEnvironmentTimerRequest(**values))

    def timer(self, timer_id: str) -> Timer:
        return self.context.timers.get(timer_id)

    def published(self, timer_id: str) -> Timer | None:
        """The last `timer` frame the fleet stream let through for ``timer_id``."""
        return self.context.fleet_stream_hub._last_timers.get(timer_id)

    async def tick_at(self, now: datetime) -> list[asyncio.Task[None]]:
        self.clock.now = now
        return await self.scheduler.tick_once()

    async def run_at(self, now: datetime) -> None:
        """One pass at ``now``, and every run it started, to the end."""
        await asyncio.gather(*await self.tick_at(now))


def _harness(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    run_timeout: timedelta = timedelta(minutes=60),
) -> Harness:
    clock = Clock(NOW)
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core, timer_clock=clock)
    worker = FakeWorker()
    streams = FakeStreams()
    sessions = SessionService(
        context.store,
        context.cache,
        context.k8s,
        worker,  # type: ignore[arg-type]
        streams,  # type: ignore[arg-type]
    )
    scheduler = TimerScheduler(
        context.timers,
        context.store,
        context.env_service,  # type: ignore[arg-type]
        sessions,
        run_timeout=run_timeout,
        clock=clock,
        reopen_delay=0,
    )
    return Harness(context, core, clock, worker, streams, scheduler)


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.005)


# --- the run, end to end ------------------------------------------------------------------


def test_a_due_timer_runs_in_the_first_available_environment_and_records_its_result(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05 / V10 / V13: the first environment in visible-name order — `Alpha` before `beta`, the
    # env ids' own order the other way round — takes the run; a case-different repo reference names
    # the same project, and another project's environment is never a candidate.
    h = _harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta")
    h.add_env(ALPHA, name="Alpha")
    h.add_env(FOREIGN, repo=OTHER_REPO, name="Aaa")
    timer = h.create(repo="PVGinkel/kubecoder", model="opus", reasoning_effort="high")
    h.streams.default = [log_frame("working", 12), b": keepalive\n\n", result_frame("All done.")]

    asyncio.run(h.run_at(AT))

    assert h.worker.created == [
        (ALPHA, HeadlessCreateRequest(model="opus", reasoning_effort="high"))
    ]
    assert h.worker.sent == [(ALPHA, "claude-1", "Triage the board.")]
    assert h.streams.opened == [("claude-1", None, None)]  # unbounded: read to the result
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "stop"]
    assert h.worker.ops(BETA) == []
    assert h.worker.ops(FOREIGN) == []
    read = h.timer(timer.timer_id)
    assert read.running is None
    assert read.last_failure is None
    assert read.last_success is not None
    assert read.last_success.model_dump() == {
        "scheduled_for": AT,
        "started_at": AT,
        "ended_at": AT,
        "env_id": ALPHA,
        "session_name": "claude-1",
        "result": "All done.",
    }
    assert read.last_scheduled_for == AT
    assert read.next_run_at is None  # a one-off, consumed
    assert h.published(timer.timer_id) == read


def test_the_create_request_carries_no_agent_env_or_strict_mcp_config(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V13: empty model / reasoning effort leave the engine's defaults, and the run's Claude keeps
    # its loopback MCP tools.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    h.create(model="", reasoning_effort=" ")

    asyncio.run(h.run_at(AT))

    [(_env, request)] = h.worker.created
    assert request == HeadlessCreateRequest()
    assert request is not None
    assert request.agent is None
    assert request.env == []
    assert request.strict_mcp_config is False


def test_the_running_record_names_the_env_and_session_while_the_run_is_in_flight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        read = h.timer(timer.timer_id)
        assert read.running is not None
        assert read.running.model_dump() == {
            "scheduled_for": AT,
            "started_at": AT,
            "env_id": ALPHA,
            "session_name": "claude-1",
            "started_environment": False,
        }
        assert h.published(timer.timer_id) == read
        gate.open()
        await run

    asyncio.run(scenario())

    assert h.timer(timer.timer_id).running is None


# --- in use --------------------------------------------------------------------------------


def test_a_working_session_passes_the_run_to_the_next_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03: only `working` counts — an idle session (an attached tmux client included) does not.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.add_env(BETA, name="beta", sessions=[session_view("claude", working=False)])
    timer = h.create()

    asyncio.run(h.run_at(AT))

    assert [env for env, _request in h.worker.created] == [BETA]
    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert success.env_id == BETA


def test_no_available_environment_skips_in_use_and_names_each_one_judged(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03 / V05: a skip records why every candidate was passed over, in pick order, and consumes
    # the occurrence — a later pass does not run it again.
    h = _harness(config, settings, metadata_store)
    h.add_env("pvginkel-kubecoder-00000a", name="a-stopped", running=False)
    h.add_env("pvginkel-kubecoder-00000b", name="b-recovery", mode=EnvMode.recovery)
    h.add_env(
        "pvginkel-kubecoder-00000c",
        name="c-working",
        sessions=[session_view("claude", working=True), session_view("claude-2", working=True)],
    )
    h.add_env("pvginkel-kubecoder-00000d", name="d-unreachable")
    h.worker.unreachable.add("pvginkel-kubecoder-00000d")
    h.add_env("pvginkel-kubecoder-00000e", name="e-setup")
    seed_worker_status(h.context.worker_status_cache, "pvginkel-kubecoder-00000e")
    h.add_env("pvginkel-kubecoder-00000f", name="f-job")
    in_flight = {"pvginkel-kubecoder-00000f": JobKind.bringup}
    h.context.env_service.job_in_flight = in_flight.get  # type: ignore[union-attr, method-assign]
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.skipped,
        TimerFailureReason.in_use,
    )
    assert (failure.env_id, failure.session_name, failure.result) == (None, None, None)
    assert failure.judged == [
        TimerJudgedEnvironment(env_id="pvginkel-kubecoder-00000a", detail="not running (stopped)"),
        TimerJudgedEnvironment(env_id="pvginkel-kubecoder-00000b", detail="in recovery mode"),
        TimerJudgedEnvironment(
            env_id="pvginkel-kubecoder-00000c", detail="sessions claude, claude-2 are working"
        ),
        TimerJudgedEnvironment(
            env_id="pvginkel-kubecoder-00000d", detail="the environment is not responding"
        ),
        TimerJudgedEnvironment(
            env_id="pvginkel-kubecoder-00000e", detail="its setup is still running"
        ),
        TimerJudgedEnvironment(
            env_id="pvginkel-kubecoder-00000f", detail="a bring-up is in flight"
        ),
    ]
    assert h.worker.created == []
    assert h.published(timer.timer_id) == h.timer(timer.timer_id)

    # The skipped occurrence is consumed: nothing re-fires or queues.
    h.worker.unreachable.clear()
    h.worker.sessions["pvginkel-kubecoder-00000c"] = []
    assert asyncio.run(h.tick_at(AT + timedelta(minutes=1))) == []
    assert h.timer(timer.timer_id).last_failure == failure


def test_the_live_read_decides_not_the_cached_session_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03: the controller's cached set moves only on worker pokes; the run asks the worker.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA, sessions=[session_view("claude", working=True)])
    seed_worker_status(
        h.context.worker_status_cache,
        ALPHA,
        setup_final=True,
        sessions=[session_view("claude", working=False)],
    )
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.in_use
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=ALPHA, detail="session claude is working")
    ]
    assert h.worker.ops(ALPHA) == ["list"]


def test_a_project_with_no_environment_skips_every_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(FOREIGN, repo=OTHER_REPO)
    timer = h.create(cron="*/5 * * * *")

    for minutes in (5, 10):
        asyncio.run(h.run_at(NOW + timedelta(minutes=minutes)))
        failure = h.timer(timer.timer_id).last_failure
        assert failure is not None
        assert (failure.outcome, failure.reason, failure.judged) == (
            TimerFailureOutcome.skipped,
            TimerFailureReason.no_environment,
            [],
        )
        assert failure.scheduled_for == NOW + timedelta(minutes=minutes)
    assert h.worker.calls == []


def test_two_runs_of_one_project_never_share_an_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18: the first run's headless session reads idle to the second's live read until its prompt
    # is sent — the fake worker never reports it at all — so only the claim keeps them apart.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha")
    h.add_env(BETA, name="beta")
    first = h.create(title="First")
    second = h.create(title="Second")
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        runs = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 2)
        gate.open()
        await asyncio.gather(*runs)

    asyncio.run(scenario())

    assert [env for env, _request in h.worker.created] == [ALPHA, BETA]
    one, two = h.timer(first.timer_id).last_success, h.timer(second.timer_id).last_success
    assert one is not None and two is not None
    assert (one.env_id, two.env_id) == (ALPHA, BETA)


def test_a_run_whose_environment_another_run_holds_skips_in_use(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    first = h.create(title="First")
    second = h.create(title="Second")
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        runs = await h.tick_at(AT)
        await _until(lambda: h.timer(second.timer_id).last_failure is not None)
        gate.open()
        await asyncio.gather(*runs)

    asyncio.run(scenario())

    failure = h.timer(second.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.in_use
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=ALPHA, detail=f"taken by the run of timer {first.timer_id}")
    ]
    assert h.timer(first.timer_id).last_success is not None
    assert len(h.worker.created) == 1

    # The claim goes with its run: the environment takes the next one.
    third = h.create(title="Third", at=AT + timedelta(minutes=1))
    asyncio.run(h.run_at(AT + timedelta(minutes=1)))
    assert h.timer(third.timer_id).last_success is not None


# --- overlap and missed occurrences -------------------------------------------------------


def test_an_occurrence_due_while_the_run_is_in_flight_is_consumed_and_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12 / ruling B2: the consume moves `lastScheduledFor` and publishes it, so `nextRunAt` reads
    # right on every client, and records nothing; the occurrence is never caught up later.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create(cron="*/5 * * * *")
    gate = Gate()
    h.streams.default = [gate, result_frame()]
    first = NOW + timedelta(minutes=5)
    second = NOW + timedelta(minutes=10)

    async def scenario() -> None:
        [run] = await h.tick_at(first)
        await _until(lambda: len(h.worker.sent) == 1)
        assert await h.tick_at(second) == []
        read = h.timer(timer.timer_id)
        assert read.last_scheduled_for == second
        assert read.next_run_at == NOW + timedelta(minutes=15)
        assert read.running is not None
        assert read.running.scheduled_for == first
        assert (read.last_success, read.last_failure) == (None, None)
        assert h.published(timer.timer_id) == read
        gate.open()
        await run

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.scheduled_for == first
    assert read.last_scheduled_for == second
    assert asyncio.run(h.tick_at(second + timedelta(minutes=1))) == []
    assert len(h.worker.created) == 1


def test_after_downtime_one_missed_occurrence_runs_scheduled_for_the_latest(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12: a controller down across five hourly occurrences runs the job once, and the record's
    # `scheduledFor` beside its `startedAt` shows the lateness.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create(cron="0 * * * *")
    late = NOW + timedelta(hours=5, minutes=2)

    asyncio.run(h.run_at(late))
    assert asyncio.run(h.tick_at(late + timedelta(seconds=30))) == []

    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert (success.scheduled_for, success.started_at) == (NOW + timedelta(hours=5), late)
    assert len(h.worker.created) == 1


# --- the drive ------------------------------------------------------------------------------


@pytest.mark.parametrize("flags", [{"is_error": True}, {"interrupted": True}])
def test_a_turn_that_did_not_complete_records_turn_error(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    flags: dict[str, bool],
) -> None:
    # V13: an error result — or a turn someone else interrupted — is not a success.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.streams.default = [result_frame("It broke.", **flags)]

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.failed,
        TimerFailureReason.turn_error,
    )
    assert (failure.env_id, failure.session_name, failure.result) == (
        ALPHA,
        "claude-1",
        "It broke.",
    )
    assert h.timer(timer.timer_id).last_success is None
    assert h.worker.ops(ALPHA)[-1] == "stop"


@pytest.mark.parametrize(
    ("failing", "session_name", "ops"),
    [
        ("create", None, ["list", "create"]),
        ("send", "claude-1", ["list", "create", "send", "stop"]),
    ],
)
def test_an_unreachable_worker_records_worker_unreachable(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    failing: str,
    session_name: str | None,
    ops: list[str],
) -> None:
    # V13: the session is ended in every outcome that created one, and only then.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.worker.fail_on.add(failing)

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.failed,
        TimerFailureReason.worker_unreachable,
    )
    assert (failure.env_id, failure.session_name) == (ALPHA, session_name)
    assert h.worker.ops(ALPHA) == ops


def test_an_environment_stopped_under_the_run_records_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate]  # the stream ends short; its reopen finds the env stopped

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        h.context.cache.set_pod(ALPHA, None)
        gate.open()
        await run

    asyncio.run(scenario())

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.worker_unreachable


def test_a_response_stream_that_ends_short_is_reopened_past_the_lines_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V13: the worker holds the turn's result until the next send or end, so a reopened stream
    # still gets it — after a clean end and after a dropped connection alike.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.streams.script = [
        [log_frame("one", 12)],
        [log_frame("two", 30), httpx.ReadTimeout("quiet")],
        [log_frame("three", 44), result_frame("Finally.")],
    ]

    asyncio.run(h.run_at(AT))

    assert [offset for _name, _wait, offset in h.streams.opened] == [None, 12, 30]
    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert success.result == "Finally."


def test_the_run_timeout_interrupts_the_turn_and_ends_the_session(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V14: the bound runs from the send.
    h = _harness(config, settings, metadata_store, run_timeout=timedelta(milliseconds=50))
    h.add_env(ALPHA)
    timer = h.create()
    h.streams.default = [log_frame("thinking", 10), HANG]

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.failed,
        TimerFailureReason.timeout,
    )
    assert (failure.env_id, failure.session_name) == (ALPHA, "claude-1")
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "interrupt", "stop"]


def test_a_long_result_is_clamped_to_its_tail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    text = "x" * 10_000 + "The end."
    h.streams.default = [result_frame(text)]

    asyncio.run(h.run_at(AT))

    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert len(success.result.encode()) == RESULT_LIMIT_BYTES
    assert success.result.startswith(CLAMP_MARK)
    assert success.result.endswith("The end.")


def test_clamp_result_keeps_short_text_and_never_splits_a_character() -> None:
    assert clamp_result("short") == "short"
    assert clamp_result("") == ""
    clamped = clamp_result("é" * RESULT_LIMIT_BYTES)
    assert clamped.startswith(CLAMP_MARK)
    assert set(clamped.removeprefix(CLAMP_MARK)) == {"é"}
    assert len(clamped.encode()) <= RESULT_LIMIT_BYTES


# --- a timer deleted mid-run ------------------------------------------------------------------


def test_a_timer_deleted_mid_run_finishes_its_run_and_does_not_come_back(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15 / ruling D1: deleting stops future runs only; the run ends its session, and its outcome
    # is discarded — no read or frame brings the timer back.
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        h.context.timers.delete(timer.timer_id)
        gate.open()
        await run

    asyncio.run(scenario())

    assert h.worker.ops(ALPHA)[-1] == "stop"
    assert h.context.timers.list() == []
    assert h.published(timer.timer_id) is None


# --- the loop -----------------------------------------------------------------------------


def test_the_loop_ticks_only_once_the_boot_roll_is_done(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: no run starts before the boot upgrade roll has finished.
    h = _harness(config, settings, metadata_store)
    passes = 0
    ticked = asyncio.Event()

    async def record() -> list[asyncio.Task[None]]:
        nonlocal passes
        passes += 1
        ticked.set()
        return []

    h.scheduler.tick_once = record  # type: ignore[method-assign]
    loop = TimerLoop(h.scheduler, tick=0.01)

    async def scenario() -> None:
        roll: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        loop.start(after=roll)
        await asyncio.sleep(0.05)
        assert passes == 0
        roll.set_result(None)
        await asyncio.wait_for(ticked.wait(), timeout=5)
        await loop.stop()

    asyncio.run(scenario())

    assert passes >= 1
    assert loop._task is None


def test_stopping_the_loop_cancels_a_run_in_flight_which_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.streams.default = [HANG]
    loop = TimerLoop(h.scheduler, tick=3600)

    async def scenario() -> None:
        roll: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        roll.set_result(None)
        h.clock.now = AT
        loop.start(after=roll)
        await _until(lambda: len(h.worker.sent) == 1)
        await loop.stop()

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.running is not None
    assert (read.last_success, read.last_failure) == (None, None)
    assert "stop" not in h.worker.ops(ALPHA)


def test_a_pass_that_raises_does_not_end_the_loop(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)

    async def boom() -> list[asyncio.Task[None]]:
        raise RuntimeError("boom")

    h.scheduler.tick_once = boom  # type: ignore[method-assign]
    asyncio.run(TimerLoop(h.scheduler).tick_once())  # must not raise


def test_both_composition_roots_wire_the_scheduler(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    production = build_context(settings, config, K8sClient(settings.namespace, FakeCoreV1(), None))
    test_root = make_context(config, settings, metadata_store)

    for context in (production, test_root):
        scheduler = context.timer_scheduler
        assert context.timer_loop._scheduler is scheduler
        assert scheduler._timers is context.timers
        assert scheduler._sessions is context.session_service
        assert scheduler._envs is context.store
        assert scheduler._env_service is context.env_service
        assert scheduler._run_timeout == timedelta(minutes=60)


def test_the_lifespan_starts_the_loop_and_stops_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    context = make_context(config, settings, metadata_store)

    with parked_watch(context.watch), TestClient(create_app(context)):
        assert context.timer_loop._task is not None
    assert context.timer_loop._task is None
