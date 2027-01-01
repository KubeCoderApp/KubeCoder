"""The timer scheduler (slice 227): a due timer runs as a headless session in the first available
environment of its project.

The worker is faked at the session service's seam, as ``test_sessions.py`` fakes it: a
``WorkerClient`` stand-in and a scripted response-stream source under a real ``SessionService``, so
the run's in-process drive goes through the same pre-flight (env status, pod IP, control token) a
surface-① call does. A start is faked at ``EnvironmentService.start`` and the ① wait on it, which
brings the environment up; the stop is the real one. Which occurrence is due is
``test_timers.py``'s.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CreateEnvironmentTimerRequest,
    Environment,
    EnvIssue,
    EnvMode,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    HeadlessStatus,
    IssueSeverity,
    ProblemType,
    SessionListResponse,
    SessionLogResponse,
    SessionMode,
    SessionView,
    StatusSnapshot,
    Timer,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerJudgedEnvironment,
    TimerLogRecord,
    TimerSuccess,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext, build_context
from kubecoder_controller.env_gate import JobKind
from kubecoder_controller.env_wait import DEFAULT_WAIT_MS, Held, answerable
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.prompt_run import (
    CLAMP_MARK,
    RESULT_LIMIT_BYTES,
    PromptRunner,
    RunFailure,
    RunRequest,
    clamp_result,
)
from kubecoder_controller.sessions import ResponseFormat, SessionService
from kubecoder_controller.timer_scheduler import TimerLoop, TimerScheduler
from kubecoder_controller.timer_store import TimerStore
from kubecoder_controller.timers import TimerService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    FakeCoreV1,
    make_context,
    parked_watch,
    seed_worker_status,
    session_view,
    write_env,
)

REPO = "KubeCoderApp/KubeCoder"
OTHER_REPO = "netide/Thing"
TOKEN = "control-token"

# 10:00 in Amsterdam (CEST, +02:00), the sample deployment's zone.
NOW = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
AT = NOW + timedelta(minutes=5)

# Seconds between a waiting run's attempts (slice 240).
QUEUE_POLL = 0.01

ALPHA = "kubecoderapp-kubecoder-000002"
BETA = "kubecoderapp-kubecoder-000001"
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


def message_frame(text: str, offset: int, *, final: bool = False) -> bytes:
    payload = {"text": text, "final": final, "turn": 1, "offset": offset}
    return f"event: message\ndata: {json.dumps(payload)}\n\n".encode()


class FakeWorker:
    """The surface-③ session calls of every env's worker, keyed back to the env by pod IP."""

    def __init__(self) -> None:
        self.envs: dict[str, str] = {}  # pod IP → env id
        self.sessions: dict[str, list[SessionView]] = {}  # env id → the live list
        self.unreachable: set[str] = set()  # env ids whose worker does not answer
        self.gone: set[str] = set()  # session names a stop answers 404 for
        self.fail_on: set[str] = set()  # ops that answer unreachable
        self.calls: list[tuple[str, str, str | None]] = []  # (op, env id, session name)
        self.created: list[tuple[str, HeadlessCreateRequest | None]] = []
        self.sent: list[tuple[str, str, HeadlessSendRequest]] = []  # (env id, session name, body)
        # Session name → the conversation a status read answers, else `<name>-conversation`.
        self.conversations: dict[str, str] = {}
        # Session name → the condensed log a log read answers, else one line naming the session.
        self.logs: dict[str, list[str]] = {}
        self.log_reads: list[tuple[str, int | None, int | None]] = []  # (session name, head, tail)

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

    async def send_headless(
        self, pod_ip: str, _token: str, name: str, request: HeadlessSendRequest
    ) -> None:
        env_id = self._do("send", pod_ip, name)
        self.sent.append((env_id, name, request))

    async def interrupt_headless(self, pod_ip: str, _token: str, name: str) -> None:
        self._do("interrupt", pod_ip, name)

    async def get_session_status(
        self, pod_ip: str, _token: str, name: str, _wait_ms: int | None
    ) -> StatusSnapshot:
        self._do("status", pod_ip, name)
        return StatusSnapshot(
            name=name,
            title=name,
            mode=SessionMode.headless,
            cwd="KubeCoder",
            last_activity_at=NOW,
            status=HeadlessStatus.idle,
            session_id=self.conversations.get(name, f"{name}-conversation"),
        )

    async def get_session_log(
        self, pod_ip: str, _token: str, name: str, head: int | None, tail: int | None
    ) -> SessionLogResponse:
        self._do("log", pod_ip, name)
        self.log_reads.append((name, head, tail))
        return SessionLogResponse(lines=self.logs.get(name, [f"the log of {name}"]))

    async def stop_session(self, pod_ip: str, _token: str, name: str) -> None:
        self._do("stop", pod_ip, name)
        if name in self.gone:
            request = httpx.Request("DELETE", f"http://{pod_ip}/sessions/{name}")
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError("not found", request=request, response=response)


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
        self,
        _pod_ip: str,
        _token: str,
        name: str,
        wait_ms: int | None,
        offset: int | None,
        response_format: ResponseFormat | None,
    ) -> _Upstream:
        # A prompt run reads the condensed frames; it never asks for a format.
        assert response_format is None
        self.opened.append((name, wait_ms, offset))
        return _Upstream(self.script.pop(0) if self.script else self.default)


@dataclass
class Harness:
    context: ControllerContext
    core: FakeCoreV1
    clock: Clock
    worker: FakeWorker
    streams: FakeStreams
    sessions: SessionService
    scheduler: TimerScheduler = field(init=False)
    ips: list[str] = field(default_factory=list)
    # A start: the env ids started, and the refusal a start answers with instead.
    started: list[str] = field(default_factory=list)
    # The overflow allowance each start asked for: the timer a scheduled firing names, else None.
    overflow_timers: list[str | None] = field(default_factory=list)
    start_refusal: ProblemException | None = None
    # Slice 240: whether a start naming a timer is an overflow start, whose pod comes up carrying
    # that timer's lease; the leases the next bring-ups carry, by env id.
    overflow_start: bool = False
    leases: dict[str, str] = field(default_factory=dict)
    # The ① waits: each hold, the gate it holds on, and what the holds answer in turn — `running`
    # brings the env up with ``settle_sessions``; `error` / `stopped` answer the env so; `None`
    # answers the budget run out. Past the script a hold answers the env as it stands, and one the
    # real wait would not answer fails the test.
    holds: list[tuple[str, EnvWait, int, bool]] = field(default_factory=list)
    settle_gate: Gate | None = None
    settles: list[EnvStatus | None] = field(default_factory=lambda: [EnvStatus.running])
    settle_sessions: Sequence[SessionView] = ()
    stopped: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        service = self.context.env_service
        real_stop = service.stop

        def stop(env_id: str) -> Environment:
            self.stopped.append(env_id)
            return real_stop(env_id)

        service.start = self._start  # type: ignore[method-assign]
        service.stop = stop  # type: ignore[method-assign]

    def new_runner(
        self,
        run_timeout: timedelta = timedelta(minutes=60),
        *,
        queue: timedelta = timedelta(0),
        recovered: bool = True,
        timers: TimerService | None = None,
    ) -> PromptRunner:
        """A runner recording forced stops on ``timers``, else on the context's; ``recovered``: its
        boot pass, with no lost run to handle, is done."""
        runner = PromptRunner(
            self.context.store,
            self.context.metadata_store,
            self.context.env_service,  # type: ignore[arg-type]
            self,  # type: ignore[arg-type]
            self.sessions,
            (timers or self.context.timers).record_forced_stop,
            (timers or self.context.timers).exists,
            run_timeout=run_timeout,
            queue=queue,
            clock=self.clock,
            reopen_delay=0,
            queue_poll=QUEUE_POLL,
        )
        if recovered:
            asyncio.run(runner.recover())
        return runner

    def new_scheduler(
        self,
        timers: TimerService,
        run_timeout: timedelta = timedelta(minutes=60),
        *,
        queue: timedelta = timedelta(0),
        recovered: bool = True,
    ) -> TimerScheduler:
        runner = self.new_runner(run_timeout, queue=queue, recovered=recovered, timers=timers)
        return TimerScheduler(timers, runner, clock=self.clock)

    def restarted(self, *, recovered: bool = True) -> tuple[TimerService, TimerScheduler]:
        """A controller restart's timers, read back off the share, and its scheduler; with
        ``recovered`` false, its runner holds every run until the boot pass."""
        timers = TimerService(
            TimerStore(self.context.metadata_store.root),
            self.context.metadata_store,
            self.context.fleet_stream_hub,
            timezone=self.context.config.timezone,
            clock=self.clock,
        )
        return timers, self.new_scheduler(timers, recovered=recovered)

    def _start(self, env_id: str, *, overflow_timer: str | None = None) -> Environment:
        if self.start_refusal is not None:
            raise self.start_refusal
        self.started.append(env_id)
        self.overflow_timers.append(overflow_timer)
        if overflow_timer is not None and self.overflow_start:
            self.leases[env_id] = overflow_timer
        meta = self.context.metadata_store
        meta.write(meta.read(env_id).model_copy(update={"op": EnvOp.start}))
        env = self.context.store.get(env_id)
        assert env is not None
        return env

    async def hold(
        self, env_id: str, env: Environment, wait: EnvWait, wait_ms: int, *, anchored: bool
    ) -> Held:
        self.holds.append((env_id, wait, wait_ms, anchored))
        if self.settle_gate is not None:
            await self.settle_gate.event.wait()
        if not self.settles:
            now = self.context.store.get(env_id)
            assert now is not None
            assert answerable(now, wait), f"no answer scripted for {env_id} ({now.status})"
            return Held(now, EnvWaitOutcome.answered)
        settle = self.settles.pop(0)
        meta = self.context.metadata_store
        if settle is EnvStatus.running:
            self._bring_up(env_id, self.settle_sessions)
        elif settle is EnvStatus.error:
            meta.append_issue(
                env_id, EnvIssue(severity=IssueSeverity.error, title="the bring-up failed")
            )
        elif settle is EnvStatus.stopped:
            meta.write(meta.read(env_id).model_copy(update={"op": EnvOp.stop}))
            self.context.cache.set_pod(env_id, None)
        answered = settle is not None
        fresh = self.context.store.get(env_id)
        assert fresh is not None
        return Held(fresh, EnvWaitOutcome.answered if answered else EnvWaitOutcome.not_answered)

    def add_env(
        self,
        env_id: str,
        *,
        repo: str = REPO,
        name: str | None = None,
        running: bool = True,
        mode: EnvMode = EnvMode.normal,
        errored: bool = False,
        sessions: Sequence[SessionView] = (),
        lease: str | None = None,
        exempt: bool = False,
        managed_by: str | None = None,
    ) -> None:
        meta = self.context.metadata_store
        manifest = {"capabilities": {"capacityExempt": True}} if exempt else None
        write_env(
            meta,
            env_id,
            repo,
            op=EnvOp.start if running else EnvOp.stop,
            manifest=manifest,
            managed_by=managed_by,
        )
        refusal = "the manifest does not parse" if mode is EnvMode.recovery else None
        meta.write(
            meta.read(env_id).model_copy(
                update={"name": name, "mode": mode, "recovery_refusal": refusal}
            )
        )
        if errored:
            meta.append_issue(
                env_id, EnvIssue(severity=IssueSeverity.error, title="the bring-up failed")
            )
        if lease is not None:
            self.leases[env_id] = lease
        if running:
            self._bring_up(env_id, sessions)

    def _bring_up(self, env_id: str, sessions: Sequence[SessionView]) -> None:
        meta = self.context.metadata_store
        meta.write(meta.read(env_id).model_copy(update={"op": EnvOp.start}))
        pod_ip = f"10.0.0.{len(self.ips) + 1}"
        self.ips.append(pod_ip)
        self.context.cache.set_pod(
            env_id,
            LivePod(
                phase="Running",
                ready=True,
                node_name="n",
                pod_ip=pod_ip,
                overflow_lease=self.leases.pop(env_id, None),
            ),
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


def make_harness(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    run_timeout: timedelta = timedelta(minutes=60),
    queue: timedelta = timedelta(0),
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
    h = Harness(context, core, clock, worker, streams, sessions)
    h.scheduler = h.new_scheduler(context.timers, run_timeout, queue=queue)
    return h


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
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta")
    h.add_env(ALPHA, name="Alpha")
    h.add_env(FOREIGN, repo=OTHER_REPO, name="Aaa")
    timer = h.create(repo="KUBECODERAPP/kubecoder", model="opus", reasoning_effort="high")
    h.streams.default = [log_frame("working", 12), b": keepalive\n\n", result_frame("All done.")]

    asyncio.run(h.run_at(AT))

    assert h.worker.created == [
        (ALPHA, HeadlessCreateRequest(model="opus", reasoning_effort="high"))
    ]
    assert h.worker.sent == [(ALPHA, "claude-1", HeadlessSendRequest(message="Triage the board."))]
    assert h.streams.opened == [("claude-1", None, None)]  # unbounded: read to the result
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "status", "log", "stop"]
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
        "conversation_id": "claude-1-conversation",
    }
    assert read.last_scheduled_for == AT
    assert read.next_run_at is None  # a one-off, consumed
    assert h.published(timer.timer_id) == read


def test_each_runs_log_is_kept_whole_beside_its_own_record_and_read_through_the_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06 / V08 / V09: the log read as the run ends its session lands beside the record of its
    # kind, as the worker answered it. A failure's log survives the next success, and a record
    # whose run left none — a failed log read, a skip — never reads the previous run's.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create(cron="*/5 * * * *")
    timers = h.context.timers
    success, failure = TimerLogRecord.success, TimerLogRecord.failure
    whole = [f"line {n}: " + "x" * 4096 for n in range(500)]
    h.worker.logs = {"claude-1": whole, "claude-2": ["the failed turn"]}
    h.streams.script = [[result_frame()], [result_frame("broke", is_error=True)]]

    asyncio.run(h.run_at(NOW + timedelta(minutes=5)))
    asyncio.run(h.run_at(NOW + timedelta(minutes=10)))
    asyncio.run(h.run_at(NOW + timedelta(minutes=15)))

    assert timers.log(timer.timer_id, success).lines == ["the log of claude-3"]
    assert timers.log(timer.timer_id, failure).lines == ["the failed turn"]
    assert timers.log(timer.timer_id).record is success

    h.worker.fail_on = {"log"}
    asyncio.run(h.run_at(NOW + timedelta(minutes=20)))
    h.worker.fail_on = set()
    h.worker.sessions[ALPHA] = [session_view("claude", working=True)]
    asyncio.run(h.run_at(NOW + timedelta(minutes=25)))

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.session_name == "claude-4"
    assert read.last_failure is not None
    assert read.last_failure.reason is TimerFailureReason.in_use
    assert timers.log(timer.timer_id, success).lines is None
    assert timers.log(timer.timer_id, failure).lines is None
    assert timers.log(timer.timer_id).record is failure


def test_the_create_request_carries_no_agent_env_or_strict_mcp_config(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V13: empty model / reasoning effort leave the engine's defaults, and the run's Claude keeps
    # its loopback MCP tools.
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
            "queued_until": None,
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
    h = make_harness(config, settings, metadata_store)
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
    # the occurrence — a later pass does not run it again. The one stopped environment has a
    # recorded error, so there is none to start either.
    h = make_harness(config, settings, metadata_store)
    h.add_env("kubecoderapp-kubecoder-00000a", name="a-stopped", running=False, errored=True)
    h.add_env("kubecoderapp-kubecoder-00000b", name="b-recovery", mode=EnvMode.recovery)
    h.add_env(
        "kubecoderapp-kubecoder-00000c",
        name="c-working",
        sessions=[session_view("claude", working=True), session_view("claude-2", working=True)],
    )
    h.add_env("kubecoderapp-kubecoder-00000d", name="d-unreachable")
    h.worker.unreachable.add("kubecoderapp-kubecoder-00000d")
    h.add_env("kubecoderapp-kubecoder-00000e", name="e-setup")
    seed_worker_status(h.context.worker_status_cache, "kubecoderapp-kubecoder-00000e")
    h.add_env("kubecoderapp-kubecoder-00000f", name="f-job")
    in_flight = {"kubecoderapp-kubecoder-00000f": JobKind.bringup}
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
        TimerJudgedEnvironment(
            env_id="kubecoderapp-kubecoder-00000a", detail="not running (stopped)"
        ),
        TimerJudgedEnvironment(env_id="kubecoderapp-kubecoder-00000b", detail="in recovery mode"),
        TimerJudgedEnvironment(
            env_id="kubecoderapp-kubecoder-00000c", detail="sessions claude, claude-2 are working"
        ),
        TimerJudgedEnvironment(
            env_id="kubecoderapp-kubecoder-00000d", detail="the environment is not responding"
        ),
        TimerJudgedEnvironment(
            env_id="kubecoderapp-kubecoder-00000e", detail="its setup is still running"
        ),
        TimerJudgedEnvironment(
            env_id="kubecoderapp-kubecoder-00000f", detail="a bring-up is in flight"
        ),
    ]
    assert h.worker.created == []
    assert h.published(timer.timer_id) == h.timer(timer.timer_id)

    # The skipped occurrence is consumed: nothing re-fires or queues.
    h.worker.unreachable.clear()
    h.worker.sessions["kubecoderapp-kubecoder-00000c"] = []
    assert asyncio.run(h.tick_at(AT + timedelta(minutes=1))) == []
    assert h.timer(timer.timer_id).last_failure == failure


def test_the_live_read_decides_not_the_cached_session_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03: the controller's cached set moves only on worker pokes; the run asks the worker.
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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

    assert sorted(env for env, _request in h.worker.created) == sorted([ALPHA, BETA])
    one, two = h.timer(first.timer_id).last_success, h.timer(second.timer_id).last_success
    assert one is not None and two is not None
    assert (one.env_id, two.env_id) == (ALPHA, BETA)


def test_a_run_whose_environment_another_run_holds_skips_in_use(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store)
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


# --- starting a stopped environment ------------------------------------------------------------


def test_a_stopped_environment_is_started_for_the_run_and_stopped_after_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05 / V06: no running environment is available, so the run starts the stopped one, holds for
    # it to settle, reads it live again, runs there, and stops it once nothing else is using it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame("Started and done.")]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        running = h.timer(timer.timer_id).running
        assert running is not None
        assert (running.env_id, running.session_name, running.started_environment) == (
            BETA,
            "claude-1",
            True,
        )
        gate.open()
        await run

    asyncio.run(scenario())

    assert h.started == [BETA]
    # Slice 240 (V03 / V06): the scheduler's own firing starts with the overflow allowance, naming
    # its timer for the lease.
    assert h.overflow_timers == [timer.timer_id]
    # The start's wait, then the guarded stop's.
    assert h.holds == [
        (BETA, EnvWait.settled, DEFAULT_WAIT_MS, True),
        (BETA, EnvWait.ready, DEFAULT_WAIT_MS, True),
    ]
    # The re-check after the wait, the run, then the guarded stop's own live read.
    assert h.worker.ops(BETA) == ["list", "create", "send", "status", "log", "stop", "list"]
    assert h.stopped == [BETA]
    assert h.context.metadata_store.read(BETA).op is EnvOp.stop
    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert (success.env_id, success.result) == (BETA, "Started and done.")


def test_the_start_takes_the_first_stopped_normal_unerrored_candidate_in_name_order(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store)
    h.add_env(
        "kubecoderapp-kubecoder-00000a", name="a-recovery", running=False, mode=EnvMode.recovery
    )
    h.add_env("kubecoderapp-kubecoder-00000b", name="b-errored", running=False, errored=True)
    h.add_env("kubecoderapp-kubecoder-00000d", name="d-stopped", running=False)
    h.add_env("kubecoderapp-kubecoder-00000c", name="C-stopped", running=False)
    timer = h.create()

    asyncio.run(h.run_at(AT))

    assert h.started == ["kubecoderapp-kubecoder-00000c"]
    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert success.env_id == "kubecoderapp-kubecoder-00000c"


@pytest.mark.parametrize(
    ("refusal", "outcome", "reason"),
    [
        (
            ProblemException(409, ProblemType.admission_blocked, "node n is at its limit"),
            TimerFailureOutcome.skipped,
            TimerFailureReason.no_capacity,
        ),
        (
            ProblemException(409, ProblemType.conflict, "environment is being deleted"),
            TimerFailureOutcome.failed,
            TimerFailureReason.start,
        ),
    ],
)
def test_a_start_refused_records_no_capacity_for_admission_and_start_otherwise(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    refusal: ProblemException,
    outcome: TimerFailureOutcome,
    reason: TimerFailureReason,
) -> None:
    # V05: the start's own admission check is the probe — it refuses before the start changes
    # anything. A refused start is not the run's to stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    h.start_refusal = refusal
    timer = h.create()

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    failure = read.last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (outcome, reason)
    if reason is TimerFailureReason.no_capacity:
        assert failure.env_id is None
        assert failure.judged == [
            TimerJudgedEnvironment(env_id=BETA, detail="not running (stopped)")
        ]
    else:
        assert failure.env_id == BETA
        assert failure.judged == [
            TimerJudgedEnvironment(env_id=BETA, detail="environment is being deleted")
        ]
    assert (h.holds, h.stopped, h.worker.calls) == ([], [], [])
    assert read.running is None


@pytest.mark.parametrize(
    ("settle", "detail"),
    [
        (EnvStatus.error, "error after its start"),
        (EnvStatus.stopped, "stopped after its start"),
    ],
)
def test_a_start_that_does_not_settle_records_failed_start(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    settle: EnvStatus,
    detail: str,
) -> None:
    # V05: an answer of error or stopped is `failed / start`; the guarded stop reads no running
    # environment and leaves it as it is.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    h.settles = [settle]
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.failed,
        TimerFailureReason.start,
    )
    assert (failure.env_id, failure.session_name) == (BETA, None)
    assert failure.judged == [TimerJudgedEnvironment(env_id=BETA, detail=detail)]
    assert h.worker.calls == []
    assert h.stopped == []


def test_a_start_that_does_not_settle_in_time_is_stopped_once_it_comes_up(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05 / V06: the start's wait runs out with the environment still coming up, so the run is
    # `failed / start`. The guarded stop holds for that bring-up, then stops it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    h.settles = [None, EnvStatus.running]
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.reason, failure.env_id) == (TimerFailureReason.start, BETA)
    assert failure.judged == [
        TimerJudgedEnvironment(
            env_id=BETA, detail="not settled 15 minutes after its start (starting)"
        )
    ]
    assert h.stopped == [BETA]
    assert h.holds == [
        (BETA, EnvWait.settled, DEFAULT_WAIT_MS, True),
        (BETA, EnvWait.ready, DEFAULT_WAIT_MS, True),
    ]
    assert h.worker.ops(BETA) == ["list"]


def test_a_start_that_never_comes_up_records_failed_start_and_is_stopped(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05 / V06: the environment is still coming up when the guarded stop's hold runs out too. The
    # run is not held behind it: the stop supersedes the bring-up and the run records its outcome.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    h.settles = [None] * 10  # every hold runs out
    timer = h.create()

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    assert read.running is None
    assert read.last_failure is not None
    assert (read.last_failure.reason, read.last_failure.env_id) == (TimerFailureReason.start, BETA)
    assert h.holds == [
        (BETA, EnvWait.settled, DEFAULT_WAIT_MS, True),
        (BETA, EnvWait.ready, DEFAULT_WAIT_MS, True),
    ]
    assert h.stopped == [BETA]
    assert h.context.metadata_store.read(BETA).op is EnvOp.stop
    assert h.worker.calls == []


def test_an_environment_taken_during_its_start_skips_in_use_and_is_left_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05 / V06: the live read after the wait finds a session working; the skip names the started
    # environment in its place among the judged, and the guarded stop leaves it to its user.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.settle_sessions = [session_view("vim", working=True)]
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason, failure.env_id) == (
        TimerFailureOutcome.skipped,
        TimerFailureReason.in_use,
        BETA,
    )
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=ALPHA, detail="session claude is working"),
        TimerJudgedEnvironment(env_id=BETA, detail="after its start: session vim is working"),
    ]
    assert h.worker.created == []
    assert h.worker.ops(BETA) == ["list", "list"]
    assert h.stopped == []


@pytest.mark.parametrize(
    ("during_the_run", "stopped"),
    [
        ("another session works", False),
        ("the run's own session still reads working", True),
        ("a stop lands under the run", False),
    ],
)
def test_the_guarded_stop_counts_every_session_but_the_runs_own(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    during_the_run: str,
    stopped: bool,
) -> None:
    # V06: an environment the run started is stopped only when nothing else is using it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        if during_the_run == "another session works":
            h.worker.sessions[BETA] = [session_view("claude", working=True)]
        elif during_the_run == "the run's own session still reads working":
            h.worker.sessions[BETA] = [
                session_view("claude-1", mode=SessionMode.headless, working=True)
            ]
        else:
            h.settles = [EnvStatus.stopped]  # the guarded stop holds for its teardown
        gate.open()
        await run

    asyncio.run(scenario())

    assert h.timer(timer.timer_id).last_success is not None
    assert h.stopped == ([BETA] if stopped else [])


def test_an_environment_another_run_is_starting_is_never_started_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18 / ruling A3: a start re-submits a bring-up for any environment not yet running, so the
    # first run's claim is all that keeps the second from starting it again.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    first = h.create(title="First")
    second = h.create(title="Second")
    h.settle_gate = Gate()

    async def scenario() -> None:
        runs = await h.tick_at(AT)
        await _until(lambda: h.timer(second.timer_id).last_failure is not None)
        assert h.settle_gate is not None
        h.settle_gate.open()
        await asyncio.gather(*runs)

    asyncio.run(scenario())

    assert h.started == [BETA]
    failure = h.timer(second.timer_id).last_failure
    assert failure is not None
    assert (failure.reason, failure.env_id) == (TimerFailureReason.in_use, None)
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=BETA, detail=f"taken by the run of timer {first.timer_id}")
    ]
    assert h.timer(first.timer_id).last_success is not None
    assert h.stopped == [BETA]


def test_a_timer_deleted_mid_run_still_stops_the_environment_it_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15 / ruling D1: the run finishes normally, guarded stop included.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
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

    assert h.stopped == [BETA]
    assert h.context.timers.list() == []
    assert h.published(timer.timer_id) is None


# --- 240: the forced stop of an environment on an overflow lease -------------------------------


def _leased_run(h: Harness, during: Callable[[], None]) -> Timer:
    """A scheduled run that starts BETA on an overflow slot, with ``during`` applied once its prompt
    is sent; answers the timer as it reads after the run."""
    h.overflow_start = True
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        during()
        gate.open()
        await run

    asyncio.run(scenario())
    return h.timer(timer.timer_id)


@pytest.mark.parametrize(
    "others",
    [
        [],
        [("claude", True)],
        [("claude", False), ("claude-9", True)],
    ],
)
def test_an_environment_started_on_an_overflow_slot_is_stopped_whatever_its_sessions(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    others: list[tuple[str, bool]],
) -> None:
    # V07 / V09: the lease, not the sessions, decides; the stop lands on the timer as
    # `lastForcedStop`, naming every session but the run's own — idle or working.
    h = make_harness(config, settings, metadata_store)

    def users_move_in() -> None:
        h.worker.sessions[BETA] = [
            session_view("claude-1", mode=SessionMode.headless, working=True),
            *(session_view(name, working=working) for name, working in others),
        ]

    timer = _leased_run(h, users_move_in)

    assert h.stopped == [BETA]
    assert timer.last_success is not None
    assert timer.last_forced_stop == TimerForcedStop(
        stopped_at=AT, env_id=BETA, sessions_ended=[name for name, _working in others]
    )
    assert h.published(timer.timer_id) == timer


def test_a_forced_stop_whose_session_read_fails_still_stops_and_says_so(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07: a failed listing holds nothing back; the record carries null for the sessions.
    h = make_harness(config, settings, metadata_store)
    timer = _leased_run(h, lambda: h.worker.fail_on.add("list"))

    assert h.stopped == [BETA]
    assert timer.last_forced_stop == TimerForcedStop(
        stopped_at=AT, env_id=BETA, sessions_ended=None
    )


def test_a_leased_environment_in_error_at_the_runs_end_is_stopped(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: the guarded stop leaves `error` as evidence; the lease does not — its dead pod counts.
    h = make_harness(config, settings, metadata_store)

    def the_pod_dies() -> None:
        pod = h.context.store.live_pod(BETA)
        assert pod is not None and pod.overflow_lease is not None
        h.context.cache.set_pod(BETA, replace(pod, phase="Failed", ready=False))

    timer = _leased_run(h, the_pod_dies)

    assert h.stopped == [BETA]
    assert timer.last_forced_stop is not None
    assert timer.last_forced_stop.env_id == BETA


def test_a_stale_lease_met_by_a_run_now_records_on_the_leases_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V20 / ruling A1: the lease is the pod's — any run that ends there stops it, and the record
    # goes on the timer whose scheduled run took the lease, not on the run's own.
    h = make_harness(config, settings, metadata_store)
    owner = h.create(title="Owner", cron="0 3 * * *")
    h.add_env(ALPHA, name="Alpha", lease=owner.timer_id)
    h.settles = []  # nothing starts: the stop's hold answers the env as it stands
    manual = h.create(title="Manual", cron="0 4 * * *")

    asyncio.run(_run_now(h, manual.timer_id))

    assert h.started == []
    assert h.stopped == [ALPHA]
    assert h.timer(manual.timer_id).last_success is not None
    assert h.timer(manual.timer_id).last_forced_stop is None
    assert h.timer(owner.timer_id).last_forced_stop == TimerForcedStop(
        stopped_at=NOW, env_id=ALPHA, sessions_ended=[]
    )


def test_a_lease_whose_timer_is_gone_is_still_stopped_and_recorded_nowhere(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V20: a deleted lease timer leaves the stop with no record and no message.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, lease="0badcafe")
    h.settles = []  # nothing starts: the stop's hold answers the env as it stands
    timer = h.create()

    asyncio.run(h.run_at(AT))

    assert h.stopped == [ALPHA]
    assert h.timer(timer.timer_id).last_forced_stop is None
    assert [t.timer_id for t in h.context.timers.list()] == [timer.timer_id]


def test_an_unleased_environment_a_run_picked_is_left_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17 / V18: no lease, nothing changes — a picked environment is the run's to use, not stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()

    asyncio.run(h.run_at(AT))

    assert h.stopped == []
    assert h.timer(timer.timer_id).last_forced_stop is None
    assert h.holds == []


def test_a_leased_environment_already_stopping_is_not_stopped_or_recorded(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Something else stopped it first: the stop is not the run's, so no record.
    h = make_harness(config, settings, metadata_store)

    def stopped_under_the_run() -> None:
        meta = h.context.metadata_store
        meta.write(meta.read(BETA).model_copy(update={"op": EnvOp.stop}))

    timer = _leased_run(h, stopped_under_the_run)

    assert h.stopped == []
    assert timer.last_forced_stop is None


# --- overlap and missed occurrences -------------------------------------------------------


# --- slice 240: a scheduled run that finds no slot waits for one (timers.queueMinutes) ----------

QUEUE = timedelta(minutes=30)
AT_CAPACITY = ProblemException(409, ProblemType.admission_blocked, "node n is at capacity")


class Slots:
    """The node's free slots, as the start's admission check counts them: a start takes one, and
    one with none free is refused admission — but a capacity-exempt env's start takes none and is
    never refused."""

    def __init__(self, h: Harness, free: int = 0) -> None:
        self.free = free
        self.refused = 0
        real = h.context.env_service.start

        def start(env_id: str, *, overflow_timer: str | None = None) -> Environment:
            env = h.context.store.get(env_id)
            assert env is not None
            if env.capabilities.capacity_exempt.enabled:
                return real(env_id, overflow_timer=overflow_timer)
            if self.free == 0:
                self.refused += 1
                raise AT_CAPACITY
            self.free -= 1
            return real(env_id, overflow_timer=overflow_timer)

        h.context.env_service.start = start  # type: ignore[method-assign]


def _queued_until(h: Harness, timer_id: str) -> datetime | None:
    running = h.timer(timer_id).running
    return None if running is None else running.queued_until


def test_a_scheduled_run_refused_admission_waits_and_starts_once_a_slot_frees(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04 / V14 / V15: the run holds no claim while it waits and says until when; the occurrence
    # due meanwhile is consumed as overlap; once a slot frees, the run starts and its queued state
    # clears with its environment.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create(cron="*/5 * * * *")
    first = NOW + timedelta(minutes=5)
    h.streams.default = [result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(first)
        await _until(lambda: slots.refused >= 2)
        read = h.timer(timer.timer_id)
        assert read.running is not None
        assert (read.running.queued_until, read.running.env_id) == (first + QUEUE, None)
        assert h.published(timer.timer_id) == read
        assert h.scheduler._runner._claims == {}
        assert await h.tick_at(first + timedelta(minutes=5)) == []
        slots.free = 1
        await run

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.running is None
    assert read.last_success is not None
    assert (read.last_success.scheduled_for, read.last_success.env_id) == (first, BETA)
    assert h.started == [BETA]
    assert h.stopped == [BETA]
    assert len(h.worker.created) == 1


def test_the_running_record_clears_its_queued_state_once_the_run_has_its_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create()
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, timer.timer_id) is not None)
        slots.free = 1
        await _until(lambda: len(h.worker.sent) == 1)
        read = h.timer(timer.timer_id)
        assert read.running is not None
        assert (read.running.env_id, read.running.queued_until) == (BETA, None)
        assert read.running.started_environment is True
        gate.open()
        await run

    asyncio.run(scenario())


def test_a_waiting_run_whose_wait_runs_out_is_skipped_no_capacity(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store, queue=timedelta(milliseconds=50))
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason) == (
        TimerFailureOutcome.skipped,
        TimerFailureReason.no_capacity,
    )
    assert failure.judged == [TimerJudgedEnvironment(env_id=BETA, detail="not running (stopped)")]
    assert slots.refused > 1  # it tried again while it waited
    assert (h.started, h.stopped, h.worker.calls) == ([], [], [])
    assert h.timer(timer.timer_id).running is None


def test_with_no_wait_configured_a_scheduled_run_refused_admission_skips_at_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18: timers.queueMinutes 0, the default, waits not at all.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create()

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.no_capacity
    assert slots.refused == 1


def test_a_run_now_refused_admission_never_waits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: a run asked for is interactive — no overflow, and no wait.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create(cron="0 3 * * *")

    asyncio.run(_run_now(h, timer.timer_id))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.no_capacity
    assert slots.refused == 1


def test_a_run_naming_no_scheduled_timer_never_waits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05: a prompt run's request names no scheduled timer (standalone_runs.py), so it never waits.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    runner = h.new_runner(queue=QUEUE)
    reports: list[object] = []

    async def report(now: object) -> None:
        reports.append(now)

    request = RunRequest(
        repo=REPO, prompt="p", model=None, reasoning_effort=None, scheduled_timer=None
    )
    end = asyncio.run(runner.run(request, "prompt run r-1", report))

    assert isinstance(end, RunFailure)
    assert end.reason is TimerFailureReason.no_capacity
    assert (slots.refused, reports) == (1, [])


def test_a_project_environment_coming_available_serves_a_waiting_run_ahead_of_the_queue(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04 / V21: the wait retries the whole pick-or-start, so the project's own environment going
    # idle serves the run with no slot — though a run that waits longer still wants one.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.add_env(BETA, name="beta", running=False)
    slots = Slots(h)
    ahead = h.create(repo=OTHER_REPO)
    behind = h.create(at=AT + timedelta(minutes=1))
    h.streams.default = [result_frame()]

    async def scenario() -> None:
        [first] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, ahead.timer_id) is not None)
        [second] = await h.tick_at(AT + timedelta(minutes=1))
        await _until(lambda: _queued_until(h, behind.timer_id) is not None)
        h.worker.sessions[ALPHA] = [session_view("claude", working=False)]
        await second
        assert _queued_until(h, ahead.timer_id) is not None
        slots.free = 1
        await first

    asyncio.run(scenario())

    served = h.timer(behind.timer_id).last_success
    assert served is not None
    assert served.env_id == ALPHA
    started = h.timer(ahead.timer_id).last_success
    assert started is not None
    assert started.env_id == FOREIGN
    assert h.started == [FOREIGN]


def test_waiting_runs_claim_a_freed_slot_first_in_first_out(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V21: a run newly fired while another waits for a slot joins the back of the queue rather
    # than take the slot that has just freed; the run that waited longer takes it.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    first = h.create(repo=OTHER_REPO)
    second = h.create(at=AT + timedelta(minutes=1))
    h.settles = [EnvStatus.running, EnvStatus.running]
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [waiting] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, first.timer_id) is not None)
        slots.free = 1
        [fired] = await h.tick_at(AT + timedelta(minutes=1))
        await _until(lambda: h.started == [FOREIGN])
        await _until(lambda: _queued_until(h, second.timer_id) is not None)
        slots.free = 1
        await _until(lambda: h.started == [FOREIGN, BETA])
        # Both settled holds are entered before either run can end: an ending run's own hold
        # would otherwise pop the settle scripted for BETA's start.
        await _until(lambda: len(h.holds) == 2)
        gate.open()
        await asyncio.gather(waiting, fired)

    asyncio.run(scenario())

    assert h.started == [FOREIGN, BETA]
    for timer, env_id in ((first, FOREIGN), (second, BETA)):
        success = h.timer(timer.timer_id).last_success
        assert success is not None
        assert success.env_id == env_id


def test_a_run_waiting_behind_another_leaves_it_the_freed_slot_though_it_polls_first(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V21: among runs already waiting, the one that waited longer takes a freed slot. The slot
    # frees just as the longer-waiting run's attempt is refused, so the run behind it polls first.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    refusing = h.context.env_service.start
    free_after_refusing: list[str] = []

    def start(env_id: str, *, overflow_timer: str | None = None) -> Environment:
        try:
            return refusing(env_id, overflow_timer=overflow_timer)
        except ProblemException:
            if env_id in free_after_refusing:
                free_after_refusing.clear()
                slots.free = 1
            raise

    h.context.env_service.start = start  # type: ignore[method-assign]
    first = h.create(repo=OTHER_REPO)
    second = h.create(at=AT + timedelta(minutes=1))
    h.settles = [EnvStatus.running, EnvStatus.running]
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        [ahead] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, first.timer_id) is not None)
        [behind] = await h.tick_at(AT + timedelta(minutes=1))
        await _until(lambda: _queued_until(h, second.timer_id) is not None)
        free_after_refusing.append(FOREIGN)
        await _until(lambda: h.started != [])
        assert h.started == [FOREIGN]
        slots.free = 1
        await _until(lambda: h.started == [FOREIGN, BETA])
        # Both settled holds are entered before either run can end: an ending run's own hold
        # would otherwise pop the settle scripted for BETA's start.
        await _until(lambda: len(h.holds) == 2)
        gate.open()
        await asyncio.gather(ahead, behind)

    asyncio.run(scenario())

    for timer, env_id in ((first, FOREIGN), (second, BETA)):
        success = h.timer(timer.timer_id).last_success
        assert success is not None
        assert success.env_id == env_id


def test_a_run_whose_candidate_is_exempt_starts_it_at_once_though_a_run_waits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V19 / review r1 B1: an exempt env wants no slot. On a full node, with an earlier run already
    # waiting for one, a run whose stopped candidate is exempt does not queue behind it: it starts
    # that env while no slot is free. The waiting run keeps its place and takes the freed slot.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(BETA, running=False, exempt=True)
    slots = Slots(h)
    first = h.create(repo=OTHER_REPO)
    second = h.create(at=AT + timedelta(minutes=1))
    h.streams.default = [result_frame()]

    async def scenario() -> None:
        [waiting] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, first.timer_id) is not None)
        [fired] = await h.tick_at(AT + timedelta(minutes=1))
        await _until(fired.done)
        assert h.started == [BETA]
        assert slots.free == 0
        assert _queued_until(h, first.timer_id) is not None
        h.settles = [EnvStatus.running]
        slots.free = 1
        await waiting

    asyncio.run(scenario())

    assert h.started == [BETA, FOREIGN]
    for timer, env_id in ((second, BETA), (first, FOREIGN)):
        success = h.timer(timer.timer_id).last_success
        assert success is not None
        assert success.env_id == env_id


def test_a_newly_fired_run_with_nothing_to_start_is_skipped_in_use_though_runs_wait(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The queue orders slots only: a run that would start nothing is skipped as it is today.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(ALPHA, sessions=[session_view("claude", working=True)])
    slots = Slots(h)
    waiting = h.create(repo=OTHER_REPO)
    busy = h.create(at=AT + timedelta(minutes=1))

    async def scenario() -> None:
        [first] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, waiting.timer_id) is not None)
        await asyncio.gather(*await h.tick_at(AT + timedelta(minutes=1)))
        slots.free = 1
        await first

    h.streams.default = [result_frame()]
    asyncio.run(scenario())

    failure = h.timer(busy.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.in_use


ENDS_UNSTARTED = "timer deleted while waiting; ends unstarted"


def test_a_waiting_run_whose_timer_is_deleted_ends_at_its_next_attempt_unstarted(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # KC-130: the timer is deleted and a slot frees as the waiting run's attempt is refused; its
    # next attempt ends it, and it starts nothing and sends nothing. Only the log tells.
    caplog.set_level(logging.INFO)
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    refusing = h.context.env_service.start
    timer = h.create()

    def start(env_id: str, *, overflow_timer: str | None = None) -> Environment:
        try:
            return refusing(env_id, overflow_timer=overflow_timer)
        except ProblemException:
            if slots.refused == 2:
                h.context.timers.delete(timer.timer_id)
                slots.free = 1
            raise

    h.context.env_service.start = start  # type: ignore[method-assign]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        async with asyncio.timeout(5):
            await run

    asyncio.run(scenario())

    assert (slots.refused, slots.free) == (2, 1)
    assert h.started == []
    assert h.worker.created == []
    assert h.context.timers.list() == []
    assert h.published(timer.timer_id) is None
    assert f"timer {timer.timer_id}: {ENDS_UNSTARTED}" in [r.getMessage() for r in caplog.records]


def test_a_waiting_run_whose_timer_is_deleted_holds_no_run_behind_it_back(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # KC-130: the run ahead in the queue is held inside an attempt when its timer is deleted, so
    # it has not yet reached the attempt that ends it; the run behind it takes the freed slot
    # meanwhile. That attempt is then refused, and the next one ends the run.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(FOREIGN, repo=OTHER_REPO, running=False)
    h.add_env(BETA, running=False)
    slots = Slots(h)
    refusing = h.context.env_service.start
    hold, entered, release = threading.Event(), threading.Event(), threading.Event()

    def start(env_id: str, *, overflow_timer: str | None = None) -> Environment:
        if env_id == FOREIGN and hold.is_set():
            hold.clear()
            entered.set()
            release.wait(5)
        return refusing(env_id, overflow_timer=overflow_timer)

    h.context.env_service.start = start  # type: ignore[method-assign]
    deleted = h.create(repo=OTHER_REPO)
    behind = h.create(at=AT + timedelta(minutes=1))
    h.streams.default = [result_frame()]

    async def scenario() -> None:
        [ahead] = await h.tick_at(AT)
        await _until(lambda: _queued_until(h, deleted.timer_id) is not None)
        [fired] = await h.tick_at(AT + timedelta(minutes=1))
        await _until(lambda: _queued_until(h, behind.timer_id) is not None)
        hold.set()
        await _until(entered.is_set)
        h.context.timers.delete(deleted.timer_id)
        slots.free = 1
        await _until(lambda: h.started == [BETA])
        release.set()
        async with asyncio.timeout(5):
            await asyncio.gather(ahead, fired)

    asyncio.run(scenario())

    assert h.started == [BETA]
    success = h.timer(behind.timer_id).last_success
    assert success is not None
    assert success.env_id == BETA
    assert [t.timer_id for t in h.context.timers.list()] == [behind.timer_id]


def test_a_scheduled_run_whose_timer_is_deleted_before_its_first_attempt_ends_unstarted(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # KC-130: with no wait configured too, a run fired for a timer deleted before it picks ends
    # at its first attempt; the environment available to it is never read.
    caplog.set_level(logging.INFO)
    h = make_harness(config, settings, metadata_store)
    h.scheduler = h.new_scheduler(h.context.timers, recovered=False)
    h.add_env(ALPHA)
    timer = h.create()

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        h.context.timers.delete(timer.timer_id)
        await h.scheduler._runner.recover()
        await run

    asyncio.run(scenario())

    assert h.worker.calls == []
    assert h.started == []
    assert h.context.timers.list() == []
    assert f"timer {timer.timer_id}: {ENDS_UNSTARTED}" in [r.getMessage() for r in caplog.records]


def test_queued_time_is_not_run_time(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15: the run timeout counts from the send, so a wait longer than it times nothing out.
    h = make_harness(
        config, settings, metadata_store, run_timeout=timedelta(milliseconds=50), queue=QUEUE
    )
    h.add_env(BETA, running=False)
    slots = Slots(h)
    timer = h.create()
    h.streams.default = [result_frame()]

    async def scenario() -> None:
        [run] = await h.tick_at(AT)
        await asyncio.sleep(0.2)
        slots.free = 1
        await run

    asyncio.run(scenario())

    assert h.timer(timer.timer_id).last_success is not None


def test_a_controller_restart_during_the_wait_records_the_run_controller_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15: the wait is lost with its controller like any run in flight, and nothing resumes it.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    Slots(h)
    timer = h.create()

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: _queued_until(h, timer.timer_id) is not None)
        await h.scheduler.stop()

    asyncio.run(crash())
    timers, scheduler = h.restarted()

    asyncio.run(_recover(scheduler))

    read = timers.get(timer.timer_id)
    assert read.running is None
    assert read.last_failure is not None
    assert (read.last_failure.reason, read.last_failure.env_id) == (
        TimerFailureReason.controller_restarted,
        None,
    )
    assert h.started == []


def test_an_occurrence_due_while_the_run_is_in_flight_is_consumed_and_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12 / ruling B2: the consume moves `lastScheduledFor` and publishes it, so `nextRunAt` reads
    # right on every client, and records nothing; the occurrence is never caught up later.
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
        ("send", "claude-1", ["list", "create", "send", "status", "log", "stop"]),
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
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store)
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
    h = make_harness(config, settings, metadata_store, run_timeout=timedelta(milliseconds=50))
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
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "interrupt", "status", "log", "stop"]


def test_a_long_result_is_clamped_to_its_tail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store)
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


# --- the conversation id ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ending", "reason", "conversation_id"),
    [
        ("turn-error", TimerFailureReason.turn_error, "0f5c2a9e"),
        ("timeout", TimerFailureReason.timeout, "0f5c2a9e"),
        ("in-use", TimerFailureReason.in_use, None),
        ("create refused", TimerFailureReason.worker_unreachable, None),
    ],
)
def test_the_failure_record_carries_the_runs_conversation_id_when_it_created_a_session(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    ending: str,
    reason: TimerFailureReason,
    conversation_id: str | None,
) -> None:
    # Slice 237 (R5): the id is the conversation the run's session was bound to, read as the run
    # ends the session; a run that created none carries none.
    h = make_harness(config, settings, metadata_store, run_timeout=timedelta(milliseconds=50))
    h.add_env(ALPHA, sessions=[session_view("claude", working=ending == "in-use")])
    timer = h.create()
    h.worker.conversations["claude-1"] = "0f5c2a9e"
    h.streams.default = (
        [HANG] if ending == "timeout" else [result_frame("It broke.", is_error=True)]
    )
    if ending == "create refused":
        h.worker.fail_on.add("create")

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    assert read.last_success is None
    assert read.last_failure is not None
    assert (read.last_failure.reason, read.last_failure.conversation_id) == (
        reason,
        conversation_id,
    )


def test_the_conversation_id_is_null_when_the_status_read_fails_and_the_success_stands(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 237: the read is best effort, and never turns a success into anything else.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.worker.fail_on.add("status")

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    assert read.last_failure is None
    assert read.last_success is not None
    assert (read.last_success.result, read.last_success.conversation_id) == ("done", None)
    assert h.worker.ops(ALPHA)[-1] == "stop"


# --- a run that raises -------------------------------------------------------------------------

UNPARSEABLE_RESULT = b"event: result\ndata: not json\n\n"


def test_a_run_that_raises_records_controller_error_and_ends_what_it_began(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ruling D1 (B7): a result the controller cannot parse is no ending the run maps. The run ends
    # its session, gives the environment it started the guarded stop, records controller-error
    # with how far it got and clears `running` — so the next occurrence runs, not overlaps.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.add_env(BETA, name="beta", running=False)
    timer = h.create(cron="*/5 * * * *")
    h.streams.default = [UNPARSEABLE_RESULT]

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    assert read.running is None
    assert read.last_success is None
    assert read.last_failure is not None
    assert read.last_failure.model_dump() == {
        "scheduled_for": AT,
        "started_at": AT,
        "ended_at": AT,
        "outcome": TimerFailureOutcome.failed,
        "reason": TimerFailureReason.controller_error,
        "env_id": BETA,
        "session_name": "claude-1",
        "result": None,
        "judged": [],
        # Read before the settle ended the session.
        "conversation_id": "claude-1-conversation",
    }
    assert h.published(timer.timer_id) == read
    # The run, its session ended, then the guarded stop's own live read.
    assert h.worker.ops(BETA) == ["list", "create", "send", "status", "log", "stop", "list"]
    assert h.stopped == [BETA]
    [raised] = [r for r in caplog.records if r.exc_info and timer.timer_id in r.getMessage()]
    assert "does not handle" in raised.getMessage()

    h.worker.sessions[ALPHA] = []
    h.streams.default = [result_frame()]
    asyncio.run(h.run_at(AT + timedelta(minutes=5)))

    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert (success.scheduled_for, success.env_id) == (AT + timedelta(minutes=5), ALPHA)


def test_a_run_that_raises_before_its_session_records_the_environment_it_picked(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ruling D1: the record carries the environment and session as far as the run got, and an
    # environment the run only picked is not the run's to stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()

    async def create_headless(_env_id: str, _request: HeadlessCreateRequest) -> StatusSnapshot:
        raise RuntimeError("the create broke")

    h.sessions.create_headless = create_headless  # type: ignore[method-assign]

    asyncio.run(h.run_at(AT))

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.outcome, failure.reason, failure.env_id, failure.session_name) == (
        TimerFailureOutcome.failed,
        TimerFailureReason.controller_error,
        ALPHA,
        None,
    )
    assert h.timer(timer.timer_id).running is None
    assert h.worker.ops(ALPHA) == ["list"]
    assert h.stopped == []


@pytest.mark.parametrize("refusals", [1, None])
def test_a_refused_record_write_is_logged_and_retried_as_controller_error(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    refusals: int | None,
) -> None:
    # Ruling D1: the record's write is part of the run. A refusal is recorded controller-error by
    # the next write; a share that refuses every write leaves `running` set, and neither the run's
    # task nor the pass dies of it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    real_finish = h.context.timers.finish
    writes: list[TimerSuccess | TimerFailure] = []
    logs: list[list[str] | None] = []

    def finish(timer_id: str, record: TimerSuccess | TimerFailure, log: list[str] | None) -> None:
        writes.append(record)
        logs.append(log)
        if refusals is None or len(writes) <= refusals:
            raise OSError("the share refused the write")
        real_finish(timer_id, record, log)

    h.context.timers.finish = finish  # type: ignore[method-assign]

    asyncio.run(h.run_at(AT))

    assert [type(record) for record in writes] == [TimerSuccess, TimerFailure]
    assert logs == [["the log of claude-1"], ["the log of claude-1"]]
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "status", "log", "stop"]
    read = h.timer(timer.timer_id)
    if refusals is None:
        assert read.running is not None
        assert read.last_failure is None
        assert any("could not be recorded" in r.getMessage() for r in caplog.records)
    else:
        assert read.running is None
        assert read.last_failure is not None
        assert (
            read.last_failure.reason,
            read.last_failure.session_name,
            read.last_failure.conversation_id,
        ) == (
            TimerFailureReason.controller_error,
            "claude-1",
            "claude-1-conversation",
        )
        assert h.context.timers.log(timer.timer_id).lines == ["the log of claude-1"]


def test_a_refused_record_write_after_the_guarded_stop_does_not_run_it_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A run on an environment it started owes the guarded stop only until that stop has run: the
    # refused write's controller-error settle leaves the environment to the first stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    real_finish = h.context.timers.finish
    writes: list[TimerSuccess | TimerFailure] = []

    def finish(timer_id: str, record: TimerSuccess | TimerFailure, log: list[str] | None) -> None:
        writes.append(record)
        if len(writes) == 1:
            raise OSError("the share refused the write")
        real_finish(timer_id, record, log)

    h.context.timers.finish = finish  # type: ignore[method-assign]

    asyncio.run(h.run_at(AT))

    assert [type(record) for record in writes] == [TimerSuccess, TimerFailure]
    assert h.started == [BETA]
    # The start's wait, then the one guarded stop's.
    assert h.holds == [
        (BETA, EnvWait.settled, DEFAULT_WAIT_MS, True),
        (BETA, EnvWait.ready, DEFAULT_WAIT_MS, True),
    ]
    assert h.worker.ops(BETA) == ["list", "create", "send", "status", "log", "stop", "list"]
    assert h.stopped == [BETA]
    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.reason, failure.env_id, failure.session_name) == (
        TimerFailureReason.controller_error,
        BETA,
        "claude-1",
    )


# --- a timer deleted mid-run ------------------------------------------------------------------


def test_a_timer_deleted_mid_run_finishes_its_run_and_does_not_come_back(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15 / ruling D1: deleting stops future runs only; the run ends its session, and its outcome
    # is discarded — no read or frame brings the timer back.
    h = make_harness(config, settings, metadata_store)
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

    assert h.worker.ops(ALPHA)[-2:] == ["log", "stop"]
    assert h.context.timers.list() == []
    assert h.published(timer.timer_id) is None
    # V09: the run's log is discarded with its outcome.
    assert not (Path(metadata_store.root) / "system" / "timer-logs").exists()


# --- run now and retention ---------------------------------------------------------------------


async def _run_now(h: Harness, timer_id: str) -> Timer:
    """A run now once the boot pass is done, and the run to its end: the timer as the route answers
    it."""
    await h.scheduler.recover()
    answered = await h.scheduler.run_now(timer_id)
    await asyncio.gather(*h.scheduler._runs)
    return h.context.timers.project(answered)


def test_run_now_takes_the_same_pick_and_start_and_leaves_the_schedule_alone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: an extra run, scheduled for the moment it was asked for, through the pick and the start
    # a due occurrence takes; `lastScheduledFor` and `nextRunAt` do not move.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha", sessions=[session_view("claude", working=True)])
    h.add_env(BETA, name="beta", running=False)
    created = h.create(cron="0 3 * * *")
    asked = NOW + timedelta(minutes=1)
    h.clock.now = asked

    answered = asyncio.run(_run_now(h, created.timer_id))

    assert answered.running is not None
    assert (answered.running.scheduled_for, answered.running.started_at) == (asked, asked)
    assert answered.running.started_environment is False
    assert (answered.last_scheduled_for, answered.next_run_at) == (None, created.next_run_at)
    assert h.started == [BETA]
    assert h.stopped == [BETA]
    read = h.timer(created.timer_id)
    assert read.running is None
    assert read.last_success is not None
    assert (read.last_success.scheduled_for, read.last_success.env_id) == (asked, BETA)
    assert (read.last_scheduled_for, read.next_run_at) == (None, created.next_run_at)
    assert h.published(created.timer_id) == read
    # Slice 240 (V06): a run asked for is an interactive start — no overflow allowance.
    assert h.overflow_timers == [None]


def test_a_pending_one_off_still_fires_at_its_at_after_a_run_now(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: the run now is not the one-off's occurrence.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()

    asyncio.run(_run_now(h, timer.timer_id))

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.scheduled_for == NOW
    assert (read.last_scheduled_for, read.next_run_at) == (None, AT)

    asyncio.run(h.run_at(AT))

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.scheduled_for == AT
    assert (read.last_scheduled_for, read.next_run_at) == (AT, None)
    assert len(h.worker.created) == 2


def test_an_occurrence_due_during_a_run_now_is_consumed_and_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17 / ruling B2: the overlap rule, as for a scheduled run — the marker moves and publishes,
    # nothing is recorded, and the occurrence never runs.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create(cron="*/5 * * * *")
    gate = Gate()
    h.streams.default = [gate, result_frame()]
    due = NOW + timedelta(minutes=5)

    async def scenario() -> None:
        await h.scheduler.recover()
        await h.scheduler.run_now(timer.timer_id)
        [run] = h.scheduler._runs
        await _until(lambda: len(h.worker.sent) == 1)
        assert await h.tick_at(due) == []
        read = h.timer(timer.timer_id)
        assert read.last_scheduled_for == due
        assert read.next_run_at == NOW + timedelta(minutes=10)
        assert read.running is not None
        assert read.running.scheduled_for == NOW
        assert (read.last_success, read.last_failure) == (None, None)
        assert h.published(timer.timer_id) == read
        gate.open()
        await run

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.scheduled_for == NOW
    assert read.last_scheduled_for == due
    assert len(h.worker.created) == 1


def test_a_run_now_waits_for_the_boot_pass_and_a_lost_run_is_in_flight_until_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16 / V17: no run starts before the boot pass, which follows the roll; a timer whose run the
    # last controller lost still reads `running`, so its run now is a 409 until the pass records it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    lost = h.create(cron="0 3 * * *", title="lost")
    fresh = h.create(cron="0 3 * * *", title="fresh")
    h.context.timers.run_now(lost.timer_id)  # the last controller's run, never finished
    timers, scheduler = h.restarted(recovered=False)

    async def scenario() -> None:
        with pytest.raises(ProblemException) as refused:
            await scheduler.run_now(lost.timer_id)
        assert (refused.value.problem.status, refused.value.problem.type) == (409, "conflict")
        await scheduler.run_now(fresh.timer_id)
        await asyncio.sleep(0.05)
        assert h.worker.calls == []
        await scheduler._runner.recover(scheduler.recover)
        await asyncio.gather(*scheduler._runs)

    asyncio.run(scenario())

    assert timers.get(fresh.timer_id).last_success is not None
    lost_failure = timers.get(lost.timer_id).last_failure
    assert lost_failure is not None
    assert lost_failure.reason is TimerFailureReason.controller_restarted


def test_a_fired_one_off_is_deleted_a_week_after_its_last_run_and_never_mid_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11: the pass deletes a fired one-off seven days after its last run — a run now restarts the
    # week, and one in flight when the week is up keeps it — and the deletion publishes.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    asyncio.run(h.run_at(AT))
    week = AT + timedelta(days=7)
    gate = Gate()
    h.streams.default = [gate, result_frame()]
    h.clock.now = week - timedelta(minutes=1)

    async def scenario() -> None:
        await h.scheduler.recover()
        await h.scheduler.run_now(timer.timer_id)
        [run] = h.scheduler._runs
        await _until(lambda: len(h.worker.sent) == 2)
        assert await h.tick_at(week) == []
        assert h.timer(timer.timer_id).running is not None
        gate.open()
        await run

    asyncio.run(scenario())

    success = h.timer(timer.timer_id).last_success
    assert success is not None
    assert success.ended_at == week
    asyncio.run(h.tick_at(week + timedelta(days=7) - timedelta(seconds=1)))
    assert h.published(timer.timer_id) == h.timer(timer.timer_id)
    asyncio.run(h.tick_at(week + timedelta(days=7)))
    assert h.context.timers.list() == []
    assert h.published(timer.timer_id) is None


# --- a one-off's retries (slice 255) -----------------------------------------------------------

HOUR = timedelta(hours=1)


def _retries(timer: Timer) -> tuple[int | None, datetime | None, bool, datetime | None]:
    return timer.failed_runs, timer.retry_at, timer.in_error, timer.next_run_at


NO_RETRIES = (None, None, False, None)


def test_a_one_offs_retry_runs_as_its_scheduled_firing_an_hour_after_the_failed_run_ended(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V02 / V07: a skipped `at` run is retried an hour after it ended. The retry is the
    # scheduler's firing, scheduled for its due time: it waits for a slot and names its timer for
    # an overflow slot, and it is consumed as its run starts — no pending retry and no next run
    # while it is in flight.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    timer = h.create()

    asyncio.run(h.run_at(AT))  # the project has no environment: skipped

    read = h.timer(timer.timer_id)
    assert read.last_failure is not None
    assert (read.last_failure.outcome, read.last_failure.reason) == (
        TimerFailureOutcome.skipped,
        TimerFailureReason.no_environment,
    )
    retry = AT + HOUR
    assert _retries(read) == (1, retry, False, retry)
    assert h.published(timer.timer_id) == read
    assert asyncio.run(h.tick_at(retry - timedelta(minutes=1))) == []

    h.add_env(BETA, running=False)
    slots = Slots(h)
    h.streams.default = [result_frame()]
    late = retry + timedelta(minutes=2)

    async def scenario() -> None:
        [run] = await h.tick_at(late)
        await _until(lambda: _queued_until(h, timer.timer_id) is not None)
        waiting = h.timer(timer.timer_id)
        assert waiting.running is not None
        assert (waiting.running.scheduled_for, waiting.running.started_at) == (retry, late)
        assert waiting.last_scheduled_for == retry
        assert _retries(waiting) == (1, None, False, None)
        assert h.published(timer.timer_id) == waiting
        slots.free = 1
        await run

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert (read.last_success.scheduled_for, read.last_success.env_id) == (retry, BETA)
    assert _retries(read) == NO_RETRIES
    assert h.published(timer.timer_id) == read
    assert h.overflow_timers == [timer.timer_id]
    assert asyncio.run(h.tick_at(late + HOUR)) == []


def test_a_one_off_whose_four_scheduled_runs_fail_is_held_in_error_until_a_run_now_succeeds(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V04 / V06: the `at` run and three hourly retries; the fourth failure is the error
    # state, which no pass retries or retires. A run now still runs it: a failed one leaves it in
    # error, a successful one ends the state, and the week counts from that run.
    h = make_harness(config, settings, metadata_store)
    timer = h.create()
    due = AT
    for failed in (1, 2, 3, 4):
        asyncio.run(h.run_at(due))
        read = h.timer(timer.timer_id)
        assert read.last_failure is not None
        assert read.last_failure.scheduled_for == due
        if failed < 4:
            assert _retries(read) == (failed, due + HOUR, False, due + HOUR)
        due += HOUR
    assert _retries(read) == (4, None, True, None)
    assert h.published(timer.timer_id) == read

    later = due + timedelta(days=30)
    assert asyncio.run(h.tick_at(later)) == []
    assert h.timer(timer.timer_id) == read

    asyncio.run(_run_now(h, timer.timer_id))
    read = h.timer(timer.timer_id)
    assert read.last_failure is not None
    assert read.last_failure.scheduled_for == later
    assert _retries(read) == (4, None, True, None)

    h.add_env(ALPHA)
    h.streams.default = [result_frame()]
    asyncio.run(_run_now(h, timer.timer_id))
    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert _retries(read) == NO_RETRIES
    assert h.published(timer.timer_id) == read
    asyncio.run(h.tick_at(later + timedelta(days=7) - timedelta(seconds=1)))
    assert h.timer(timer.timer_id) == read
    asyncio.run(h.tick_at(later + timedelta(days=7)))
    assert h.context.timers.list() == []


def test_a_retry_due_while_a_run_now_is_in_flight_waits_it_out(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07: the overlap rule does not take a pending retry. It stays the timer's next run past its
    # time, and the first pass after the run now ends — failed, so the retries stand — starts it,
    # scheduled for its due time.
    h = make_harness(config, settings, metadata_store)
    timer = h.create()
    asyncio.run(h.run_at(AT))
    retry = AT + HOUR
    h.add_env(ALPHA)
    gate = Gate()
    h.streams.default = [gate, result_frame("boom", is_error=True)]
    asked = retry - timedelta(minutes=5)
    h.clock.now = asked

    async def scenario() -> None:
        await h.scheduler.recover()
        await h.scheduler.run_now(timer.timer_id)
        [run] = h.scheduler._runs
        await _until(lambda: len(h.worker.sent) == 1)
        assert await h.tick_at(retry + timedelta(minutes=1)) == []
        read = h.timer(timer.timer_id)
        assert read.running is not None
        assert read.running.scheduled_for == asked
        assert (read.last_scheduled_for, *_retries(read)) == (AT, 1, retry, False, retry)
        gate.open()
        await run
        read = h.timer(timer.timer_id)
        assert read.last_failure is not None
        assert read.last_failure.reason is TimerFailureReason.turn_error
        assert _retries(read) == (1, retry, False, retry)
        h.streams.default = [result_frame()]
        await h.run_at(retry + timedelta(minutes=2))

    asyncio.run(scenario())

    read = h.timer(timer.timer_id)
    assert read.last_success is not None
    assert read.last_success.scheduled_for == retry
    assert _retries(read) == NO_RETRIES
    assert len(h.worker.created) == 2


def test_a_scheduled_run_lost_to_a_restart_is_a_failed_run_and_the_retries_survive_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V08: the `at` run a restart lost counts, and so does a retry's run, though the retry was
    # consumed as it started; the count and the pending retry are read back off the share.
    h = make_harness(config, settings, metadata_store, queue=QUEUE)
    h.add_env(BETA, running=False)
    Slots(h)
    timer = h.create()

    async def crash(scheduler: TimerScheduler, now: datetime) -> None:
        h.clock.now = now
        await scheduler.tick_once()
        await _until(lambda: _queued_until(h, timer.timer_id) is not None)
        await scheduler.stop()  # the run dies with its controller, `running` still set

    def restart(now: datetime) -> tuple[TimerService, TimerScheduler]:
        h.clock.now = now
        timers, _ = h.restarted()
        return timers, h.new_scheduler(timers, queue=QUEUE)

    asyncio.run(crash(h.scheduler, AT))
    back = AT + timedelta(minutes=3)
    timers, scheduler = restart(back)
    asyncio.run(_recover(scheduler))

    read = timers.get(timer.timer_id)
    assert read.last_failure is not None
    assert read.last_failure.reason is TimerFailureReason.controller_restarted
    retry = back + HOUR
    assert _retries(read) == (1, retry, False, retry)
    assert h.published(timer.timer_id) == read

    asyncio.run(crash(scheduler, retry))
    again = retry + timedelta(minutes=4)
    timers, scheduler = restart(again)
    lost = timers.get(timer.timer_id)
    assert lost.running is not None
    assert lost.running.scheduled_for == retry
    assert _retries(lost) == (1, None, False, None)
    asyncio.run(_recover(scheduler))

    read = timers.get(timer.timer_id)
    assert read.last_failure is not None
    assert read.last_failure.scheduled_for == retry
    assert _retries(read) == (2, again + HOUR, False, again + HOUR)
    assert h.started == []


def test_a_run_now_lost_to_a_restart_is_no_failed_run_of_the_retries(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06 / V08: the boot pass tells the lost run now from a scheduled run, and leaves the count
    # and the pending retry as they were.
    h = make_harness(config, settings, metadata_store)
    timer = h.create()
    asyncio.run(h.run_at(AT))
    retry = AT + HOUR
    h.clock.now = AT + timedelta(minutes=10)
    h.context.timers.run_now(timer.timer_id)  # the last controller's run, never finished
    timers, scheduler = h.restarted()

    asyncio.run(_recover(scheduler))

    read = timers.get(timer.timer_id)
    assert read.running is None
    assert read.last_failure is not None
    assert read.last_failure.reason is TimerFailureReason.controller_restarted
    assert _retries(read) == (1, retry, False, retry)


def test_a_cron_timers_skipped_run_is_not_retried_and_waits_for_its_next_occurrence(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03: D268 holds for a recurring timer — no run an hour after the skip, no retry state.
    h = make_harness(config, settings, metadata_store)
    timer = h.create(cron="0 3 * * *")
    occurrence = datetime(2026, 9, 19, 1, 0, tzinfo=UTC)  # 03:00 in Amsterdam

    asyncio.run(h.run_at(occurrence))

    read = h.timer(timer.timer_id)
    assert read.last_failure is not None
    assert read.last_failure.outcome is TimerFailureOutcome.skipped
    assert _retries(read) == (None, None, False, occurrence + timedelta(days=1))
    assert asyncio.run(h.tick_at(occurrence + HOUR)) == []
    assert asyncio.run(h.tick_at(occurrence + timedelta(hours=23, minutes=59))) == []
    assert h.timer(timer.timer_id) == read


# --- the boot pass ------------------------------------------------------------------------------


async def _recover(scheduler: TimerScheduler) -> None:
    """The boot pass, and every guarded stop it started, to the end."""
    await asyncio.gather(*await scheduler.recover())


def test_the_boot_pass_records_a_lost_run_ends_its_session_and_stops_the_env_it_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: a crash leaves the pod and the run's session alive. The next controller records the run
    # lost, ends the session, and gives the environment the run started its guarded stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    earlier = TimerFailure(
        scheduled_for=NOW,
        started_at=NOW,
        ended_at=NOW,
        outcome=TimerFailureOutcome.failed,
        reason=TimerFailureReason.turn_error,
    )
    h.context.timers.finish(timer.timer_id, earlier, ["the earlier failure"])
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        await h.scheduler.stop()  # the run dies with its controller, `running` still set

    asyncio.run(crash())
    h.clock.now = AT + timedelta(minutes=3)
    timers, scheduler = h.restarted()

    asyncio.run(_recover(scheduler))

    # V08: the lost run's record has no log, and never reads the earlier failure's.
    assert timers.log(timer.timer_id).lines is None
    read = timers.get(timer.timer_id)
    assert read.running is None
    assert read.last_failure is not None
    assert read.last_failure.model_dump() == {
        "scheduled_for": AT,
        "started_at": AT,
        "ended_at": AT + timedelta(minutes=3),
        "outcome": TimerFailureOutcome.failed,
        "reason": TimerFailureReason.controller_restarted,
        "env_id": BETA,
        "session_name": "claude-1",
        "result": None,
        "judged": [],
        # The id is read only as a run ends its session, and this one never got there.
        "conversation_id": None,
    }
    assert h.published(timer.timer_id) == read
    assert h.worker.ops(BETA)[-2:] == ["stop", "list"]
    assert h.stopped == [BETA]

    # The pass runs once: the next boot has nothing left to recover.
    asyncio.run(_recover(scheduler))
    assert h.stopped == [BETA]


def test_the_boot_pass_stops_the_env_it_started_once_the_roll_has_brought_it_back(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16 / V06: a deploy rolls every running environment, so the one the lost run started is still
    # coming up when the boot pass reaches it, and its session went with the old pod. The guarded
    # stop holds for the roll's bring-up, then stops it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        await h.scheduler.stop()

    asyncio.run(crash())
    h.context.cache.set_pod(BETA, None)  # the roll: the old pod is gone, the bring-up submitted
    assert h.context.store.get(BETA).status is EnvStatus.starting  # type: ignore[union-attr]
    h.settles = [EnvStatus.running]
    timers, scheduler = h.restarted()

    asyncio.run(_recover(scheduler))

    failure = timers.get(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.controller_restarted
    assert h.stopped == [BETA]
    assert h.holds[-1] == (BETA, EnvWait.ready, DEFAULT_WAIT_MS, True)


def test_no_run_takes_an_env_the_boot_pass_is_stopping(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18: the boot pass holds the environment a lost run started until its guarded stop is done,
    # against every run the first tick starts, the lost run's own timer's next one included.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create(cron="*/5 * * * *")
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        await h.scheduler.stop()

    asyncio.run(crash())
    h.streams.default = [result_frame()]
    h.settle_gate = Gate()
    timers, h.scheduler = h.restarted()

    async def boot() -> None:
        stops = await h.scheduler.recover()
        await h.run_at(AT + timedelta(minutes=5))
        assert h.settle_gate is not None
        h.settle_gate.open()
        await asyncio.gather(*stops)

    asyncio.run(boot())

    failure = timers.get(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.reason, failure.scheduled_for) == (
        TimerFailureReason.in_use,
        AT + timedelta(minutes=5),
    )
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=BETA, detail=f"taken by the run of timer {timer.timer_id}")
    ]
    assert len(h.worker.created) == 1
    assert h.stopped == [BETA]


def test_the_boot_pass_leaves_an_env_the_run_did_not_start_and_a_session_already_gone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: a deploy rolls the environment and takes the session with it; the run is recorded all
    # the same, and an environment the run only picked is not the run's to stop.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha")
    timer = h.create()
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        await h.scheduler.stop()

    asyncio.run(crash())
    h.worker.gone.add("claude-1")
    timers, scheduler = h.restarted()

    asyncio.run(_recover(scheduler))

    failure = timers.get(timer.timer_id).last_failure
    assert failure is not None
    assert (failure.reason, failure.env_id, failure.session_name) == (
        TimerFailureReason.controller_restarted,
        ALPHA,
        "claude-1",
    )
    assert h.worker.ops(ALPHA)[-1] == "stop"
    assert h.stopped == []


def test_the_boot_pass_cleans_up_after_a_lost_run_whose_timer_is_gone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ruling D1 holds across a restart: a timer deleted before the boot pass stays deleted, and
    # its lost run's session and environment are cleaned up all the same.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)
    timer = h.create()
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 1)
        await h.scheduler.stop()

    asyncio.run(crash())
    timers, scheduler = h.restarted()
    timers.delete(timer.timer_id)

    asyncio.run(_recover(scheduler))

    assert timers.list() == []
    assert h.published(timer.timer_id) is None
    assert h.worker.ops(BETA)[-2:] == ["stop", "list"]
    assert h.stopped == [BETA]


@pytest.mark.parametrize("failing", ["record", "session end"])
def test_a_boot_pass_step_that_raises_for_one_lost_run_strands_no_other(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    failing: str,
) -> None:
    # Ruling D1 (B11): each lost run is settled on its own. The first one's record write or
    # session end raises a non-Problem error; its later steps still run, and the lost run after it
    # is recorded, its session ended and the environment it started stopped.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="Alpha", running=False)
    h.add_env(BETA, name="beta", running=False)
    first = h.create(title="First")
    second = h.create(title="Second")
    h.settles = [EnvStatus.running, EnvStatus.running]
    h.streams.default = [HANG]

    async def crash() -> None:
        await h.tick_at(AT)
        await _until(lambda: len(h.worker.sent) == 2)
        await h.scheduler.stop()

    asyncio.run(crash())
    timers, scheduler = h.restarted()
    assert [timer.timer_id for timer in timers.in_flight()] == [first.timer_id, second.timer_id]
    lost = {
        timer.timer_id: timer.running for timer in timers.in_flight() if timer.running is not None
    }
    first_run, second_run = lost[first.timer_id], lost[second.timer_id]
    assert first_run.env_id is not None
    assert second_run.env_id is not None
    if failing == "record":
        real_finish = timers.finish

        def finish(
            timer_id: str, record: TimerSuccess | TimerFailure, log: list[str] | None
        ) -> None:
            if timer_id == first.timer_id:
                raise OSError("the share refused the write")
            real_finish(timer_id, record, log)

        timers.finish = finish  # type: ignore[method-assign]
    else:
        real_stop = h.sessions.stop

        async def stop(env_id: str, name: str) -> None:
            if name == first_run.session_name:
                raise RuntimeError("the session end broke")
            await real_stop(env_id, name)

        h.sessions.stop = stop  # type: ignore[method-assign]

    asyncio.run(_recover(scheduler))

    read = timers.get(second.timer_id)
    assert read.running is None
    assert read.last_failure is not None
    assert (read.last_failure.reason, read.last_failure.env_id, read.last_failure.session_name) == (
        TimerFailureReason.controller_restarted,
        second_run.env_id,
        second_run.session_name,
    )
    assert h.published(second.timer_id) == read
    assert h.worker.ops(second_run.env_id)[-2:] == ["stop", "list"]
    assert sorted(h.stopped) == sorted([ALPHA, BETA])
    recorded = timers.get(first.timer_id)
    if failing == "record":
        assert recorded.running is not None
        assert h.worker.ops(first_run.env_id)[-2:] == ["stop", "list"]
    else:
        assert recorded.running is None
        assert recorded.last_failure is not None
        assert recorded.last_failure.reason is TimerFailureReason.controller_restarted


# --- the loop -----------------------------------------------------------------------------


def test_the_loop_runs_the_boot_pass_once_the_roll_is_done_and_before_the_first_tick(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: the boot pass runs before the first tick picks anything.
    h = make_harness(config, settings, metadata_store)
    order: list[str] = []
    ticked = asyncio.Event()

    async def recover() -> None:
        order.append("recover")

    async def tick() -> list[asyncio.Task[None]]:
        order.append("tick")
        ticked.set()
        return []

    h.scheduler.tick_once = tick  # type: ignore[method-assign]
    loop = TimerLoop(h.scheduler, recover, tick=3600)

    async def scenario() -> None:
        roll: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        loop.start(after=roll)
        await asyncio.sleep(0.05)
        assert order == []
        roll.set_result(None)
        await asyncio.wait_for(ticked.wait(), timeout=5)
        await loop.stop()

    asyncio.run(scenario())

    assert order == ["recover", "tick"]


def test_the_loop_ticks_only_once_the_boot_roll_is_done(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: no run starts before the boot upgrade roll has finished.
    h = make_harness(config, settings, metadata_store)
    passes = 0
    ticked = asyncio.Event()

    async def record() -> list[asyncio.Task[None]]:
        nonlocal passes
        passes += 1
        ticked.set()
        return []

    h.scheduler.tick_once = record  # type: ignore[method-assign]
    loop = TimerLoop(h.scheduler, h.scheduler.recover, tick=0.01)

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
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    timer = h.create()
    h.streams.default = [HANG]
    loop = TimerLoop(h.scheduler, h.scheduler.recover, tick=3600)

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
    h = make_harness(config, settings, metadata_store)

    async def boom() -> list[asyncio.Task[None]]:
        raise RuntimeError("boom")

    h.scheduler.tick_once = boom  # type: ignore[method-assign]
    asyncio.run(TimerLoop(h.scheduler, h.scheduler.recover).tick_once())  # must not raise


def test_both_composition_roots_wire_the_scheduler(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    production = build_context(settings, config, K8sClient(settings.namespace, FakeCoreV1(), None))
    test_root = make_context(config, settings, metadata_store)

    for context in (production, test_root):
        scheduler = context.timer_scheduler
        runner = context.prompt_runner
        standalone = context.standalone_runs
        assert context.timer_loop._scheduler is scheduler
        # The loop's boot pass: the timers' own, then the standalone runs', then picks open.
        boot = context.timer_loop._recover
        assert isinstance(boot, partial)
        assert (boot.func, boot.args) == (runner.recover, (scheduler.recover, standalone.recover))
        assert standalone._runner is runner
        assert scheduler._timers is context.timers
        assert scheduler._runner is runner
        assert runner._sessions is context.session_service
        assert runner._envs is context.store
        assert runner._meta is context.metadata_store
        assert runner._env_service is context.env_service
        assert runner._waiter is context.env_waiter
        assert runner._run_timeout == timedelta(minutes=60)
        assert runner._queue == timedelta(0)


def test_the_lifespan_starts_the_loop_and_stops_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    context = make_context(config, settings, metadata_store)

    with parked_watch(context.watch), TestClient(create_app(context)):
        assert context.timer_loop._task is not None
    assert context.timer_loop._task is None
