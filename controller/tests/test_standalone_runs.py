"""Standalone prompt runs (slice 237): one prompt asked for through ``POST /prompt-runs`` and run
as a timer's run is, with no timer around it — and the cleanup a controller restart owes one.

The harness is ``test_timer_scheduler.py``'s: the worker faked at the session service's seam, and a
start faked at ``EnvironmentService.start`` and its wait. The run's every ending is the runner's
(``test_prompt_run.py``) and the timers' (``test_timer_scheduler.py``); here is what a standalone
run adds around it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CreatePromptRunRequest,
    HeadlessCreateRequest,
    HeadlessSendRequest,
    PromptRunOutcome,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerJudgedEnvironment,
    TimerSuccess,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.prompt_run import PromptRunner
from kubecoder_controller.standalone_run_store import StandaloneRunStore, StoredRun
from kubecoder_controller.standalone_runs import StandaloneRunService
from kubecoder_controller.timers import MAX_PROMPT_LENGTH
from kubecoder_controller.webhooks import WebhookSender

from .conftest import make_context, parked_watch
from .test_timer_scheduler import (
    ALPHA,
    BETA,
    HANG,
    NOW,
    REPO,
    Gate,
    Harness,
    _until,
    make_harness,
    result_frame,
)

BOT = {"Authorization": "Bearer test-token"}  # sample_settings' `bot` client

BODY = {"repo": REPO, "prompt": "Triage the board."}

HOOK = "https://hooks.example/prompt-runs"


class Receiver:
    """A webhook receiver behind a mock transport: each body it got, the environments stopped by
    then, and ``status`` for its answer."""

    def __init__(self, h: Harness | None = None, status: int = 204) -> None:
        self.h = h
        self.status = status
        self.bodies: list[dict[str, Any]] = []
        self.stopped_then: list[list[str]] = []
        self.lock = threading.Lock()  # the route test's receiver answers on the app's loop thread

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == HOOK
        with self.lock:
            self.bodies.append(json.loads(request.content))
            self.stopped_then.append(list(self.h.stopped) if self.h is not None else [])
        return httpx.Response(self.status)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _service(
    h: Harness, runner: PromptRunner | None = None, receiver: Receiver | None = None
) -> StandaloneRunService:
    """A standalone run service over the share, on ``runner`` — else the one the harness's timers
    run on, so the two kinds share their claims — delivering to ``receiver``."""
    client = httpx.AsyncClient(transport=(receiver or Receiver(h)).transport())
    return StandaloneRunService(
        StandaloneRunStore(h.context.metadata_store.root),
        runner or h.scheduler._runner,
        WebhookSender(client),
        clock=h.clock,
    )


def _in_flight(h: Harness) -> list[StoredRun]:
    return StandaloneRunStore(h.context.metadata_store.root).in_flight()


def _request(**fields: Any) -> CreatePromptRunRequest:
    return CreatePromptRunRequest.model_validate({**BODY, **fields})


# --- the run --------------------------------------------------------------------------------------


def test_a_run_answers_its_id_at_once_and_keeps_its_progress_on_the_share_until_it_ends(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V11: a repo and a prompt, plus the timer's model and reasoning effort, run through the
    # mechanism a timer's run takes. The id comes back before the run has picked; the run's
    # progress follows it on the share, and goes once the run has ended.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    receiver = Receiver(h)
    service = _service(h, receiver=receiver)
    gate = Gate()
    h.streams.default = [gate, result_frame("All done.")]

    async def scenario() -> str:
        run_id = await service.start(_request(model="opus", reasoningEffort="high"))
        assert re.fullmatch(r"[0-9a-f]{16}", run_id)
        assert _in_flight(h) == [StoredRun(run_id=run_id, repo=REPO, asked_at=NOW)]
        await _until(lambda: len(h.worker.sent) == 1)
        assert _in_flight(h) == [
            StoredRun(
                run_id=run_id,
                repo=REPO,
                asked_at=NOW,
                env_id=ALPHA,
                session_name="claude-1",
                started_environment=False,
            )
        ]
        gate.open()
        await asyncio.gather(*service._tasks)
        return run_id

    asyncio.run(scenario())

    assert h.worker.created == [
        (ALPHA, HeadlessCreateRequest(model="opus", reasoning_effort="high"))
    ]
    assert h.worker.sent == [(ALPHA, "claude-1", HeadlessSendRequest(message="Triage the board."))]
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "status", "log", "stop"]
    assert _in_flight(h) == []
    # V11: asked for with no webhook, the run is fire-and-forget.
    assert receiver.bodies == []


def test_an_env_the_run_started_is_its_to_stop_and_the_share_says_so_mid_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V12: the start and the guarded stop are a timer run's; the share records that the run
    # started its environment, which is what a restart's cleanup reads.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, running=False)
    service = _service(h)
    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def scenario() -> None:
        await service.start(_request(model="", reasoningEffort=" "))
        await _until(lambda: len(h.worker.sent) == 1)
        [run] = _in_flight(h)
        assert (run.env_id, run.session_name, run.started_environment) == (BETA, "claude-1", True)
        gate.open()
        await asyncio.gather(*service._tasks)

    asyncio.run(scenario())

    # An empty engine parameter is the engine's default, as a timer's is.
    assert h.worker.created == [(BETA, HeadlessCreateRequest(model=None, reasoning_effort=None))]
    assert (h.started, h.stopped) == ([BETA], [BETA])
    # Slice 240 (V05): a prompt-API run's start never takes the overflow allowance.
    assert h.overflow_timers == [None]
    assert _in_flight(h) == []


def test_timer_runs_and_standalone_runs_never_share_an_environment(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # One set of claims serves both kinds: a timer run skips the environment a standalone run
    # holds, naming it as the holder, and a standalone run skips the one a timer run holds.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    service = _service(h)
    timer = h.create(cron="*/5 * * * *")
    gate = Gate()
    h.streams.default = [gate, result_frame()]
    due = NOW + timedelta(minutes=5)

    async def scenario() -> str:
        run_id = await service.start(_request())
        await _until(lambda: len(h.worker.sent) == 1)
        await h.run_at(due)
        gate.open()
        await asyncio.gather(*service._tasks)
        return run_id

    run_id = asyncio.run(scenario())

    failure = h.timer(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.in_use
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=ALPHA, detail=f"taken by the run of prompt run {run_id}")
    ]

    gate = Gate()
    h.streams.default = [gate, result_frame()]

    async def reverse() -> str:
        [run] = await h.tick_at(due + timedelta(minutes=5))
        await _until(lambda: len(h.worker.sent) == 2)
        run_id = await service.start(_request())
        await asyncio.gather(*service._tasks)
        gate.open()
        await run
        return run_id

    with caplog.at_level(logging.INFO):
        second = asyncio.run(reverse())

    assert [env for env, _request in h.worker.created] == [ALPHA, ALPHA]
    skipped = (
        f"prompt run {second}: run skipped / in-use — judged {ALPHA}: taken by the run of "
        f"timer {timer.timer_id}"
    )
    assert any(r.getMessage() == skipped for r in caplog.records)
    assert h.timer(timer.timer_id).last_success is not None
    assert _in_flight(h) == []


# --- the webhook ----------------------------------------------------------------------------------


def test_a_run_with_a_webhook_delivers_its_success_and_log_once_its_guarded_stop_is_done(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03 / V10: the outcome goes to the webhook once the run has fully ended — after the guarded
    # stop of the environment it started — as the record a timer's `lastSuccess` would hold, with
    # the moment the run was asked for as its schedule and start, and its condensed log beside it.
    # The clock moves between the asking and the end, so the two moments differ.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, running=False)
    h.worker.conversations["claude-1"] = "0f5c2a9e"
    receiver = Receiver(h)
    service = _service(h, receiver=receiver)
    h.streams.default = [result_frame("All done.")]
    ended = NOW + timedelta(minutes=7)

    async def scenario() -> str:
        run_id = await service.start(_request(webhookUrl=HOOK))
        h.clock.now = ended
        await asyncio.gather(*service._tasks)
        await _until(lambda: len(receiver.bodies) == 1)
        return run_id

    run_id = asyncio.run(scenario())

    [body] = receiver.bodies
    assert body["failure"] is None
    assert PromptRunOutcome.model_validate(body) == PromptRunOutcome(
        run_id=run_id,
        repo=REPO,
        success=TimerSuccess(
            scheduled_for=NOW,
            started_at=NOW,
            ended_at=ended,
            env_id=BETA,
            session_name="claude-1",
            result="All done.",
            conversation_id="0f5c2a9e",
        ),
        log=["the log of claude-1"],
    )
    assert receiver.stopped_then == [[BETA]]


@pytest.mark.parametrize(
    ("envs", "frames", "failure", "log"),
    [
        pytest.param(
            [],
            [],
            TimerFailure(
                scheduled_for=NOW,
                started_at=NOW,
                ended_at=NOW,
                outcome=TimerFailureOutcome.skipped,
                reason=TimerFailureReason.no_environment,
            ),
            None,
            id="skipped-no-environment",
        ),
        pytest.param(
            [ALPHA],
            [result_frame("It broke.", is_error=True)],
            TimerFailure(
                scheduled_for=NOW,
                started_at=NOW,
                ended_at=NOW,
                outcome=TimerFailureOutcome.failed,
                reason=TimerFailureReason.turn_error,
                env_id=ALPHA,
                session_name="claude-1",
                result="It broke.",
                conversation_id="claude-1-conversation",
            ),
            ["the log of claude-1"],
            id="failed-turn-error",
        ),
    ],
)
def test_a_run_that_did_not_succeed_delivers_its_failure(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    envs: list[str],
    frames: list[bytes],
    failure: TimerFailure,
    log: list[str] | None,
) -> None:
    # V10 / V11: a skip is delivered like any other outcome, never held until an environment exists
    # (D268); a receiver tells a failure from a success by which record is set. A run that reached
    # no session has no log.
    h = make_harness(config, settings, metadata_store)
    for env_id in envs:
        h.add_env(env_id)
    h.streams.default = frames
    receiver = Receiver(h)
    service = _service(h, receiver=receiver)

    async def scenario() -> str:
        run_id = await service.start(_request(webhookUrl=HOOK))
        await asyncio.gather(*service._tasks)
        await _until(lambda: len(receiver.bodies) == 1)
        return run_id

    run_id = asyncio.run(scenario())

    [body] = receiver.bodies
    assert (body["success"], body["log"]) == (None, log)
    assert PromptRunOutcome.model_validate(body) == PromptRunOutcome(
        run_id=run_id, repo=REPO, failure=failure, log=log
    )


def test_stopping_the_service_drops_the_deliveries_still_pending(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04: a delivery lives in memory only; a controller shutdown drops one still retrying.
    h = make_harness(config, settings, metadata_store)
    receiver = Receiver(h, status=503)
    service = _service(h, receiver=receiver)

    async def scenario() -> None:
        await service.start(_request(webhookUrl=HOOK))
        await asyncio.gather(*service._tasks)
        await _until(lambda: len(receiver.bodies) == 1)
        assert len(service._webhooks._tasks) == 1  # waiting to retry
        await service.stop()
        await asyncio.sleep(0.01)
        assert service._webhooks._tasks == set()

    asyncio.run(scenario())

    assert len(receiver.bodies) == 1


# --- the route ------------------------------------------------------------------------------------


def _until_none_in_flight(metadata_store: MetadataStore) -> None:
    deadline = time.monotonic() + 5
    while StandaloneRunStore(metadata_store.root).in_flight():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_the_route_accepts_a_repo_with_no_environment_and_answers_a_fresh_id_each_time(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # V11: `202` at once, with a random id; a project with no environment is accepted, and its run
    # is skipped `no-environment`, never held until one exists (D268).
    context = make_context(config, settings, metadata_store)
    with (
        caplog.at_level(logging.INFO),
        parked_watch(context.watch),
        TestClient(create_app(context)) as client,
    ):
        answers = [
            client.post("/prompt-runs", headers=BOT, json={**BODY, "repo": "netide/Thing"})
            for _ in range(2)
        ]
        _until_none_in_flight(metadata_store)

    assert [a.status_code for a in answers] == [202, 202]
    ids = [a.json()["runId"] for a in answers]
    assert [a.json() for a in answers] == [{"runId": run_id} for run_id in ids]
    assert ids[0] != ids[1]
    for run_id in ids:
        assert any(
            r.getMessage() == f"prompt run {run_id}: run skipped / no-environment"
            for r in caplog.records
        )


def test_the_route_delivers_the_runs_outcome_to_its_webhook_under_the_id_it_answered(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03 / V11: through the route and the lifespan's boot pass, a project with no environment has
    # its skip delivered to the webhook the request named.
    receiver = Receiver()
    context = make_context(config, settings, metadata_store, webhook_transport=receiver.transport())
    with parked_watch(context.watch), TestClient(create_app(context)) as client:
        answer = client.post(
            "/prompt-runs",
            headers=BOT,
            json={**BODY, "repo": "netide/Thing", "webhookUrl": HOOK},
        )
        deadline = time.monotonic() + 5
        while not receiver.bodies:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    assert answer.status_code == 202, answer.text
    [body] = receiver.bodies
    assert (body["runId"], body["repo"]) == (answer.json()["runId"], "netide/Thing")
    assert (body["failure"]["outcome"], body["failure"]["reason"]) == ("skipped", "no-environment")


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"prompt": ""}, id="prompt-empty"),
        pytest.param({"prompt": " \n "}, id="prompt-blank"),
        pytest.param({"prompt": "x" * (MAX_PROMPT_LENGTH + 1)}, id="prompt-too-long"),
        pytest.param({"repo": "KubeCoder"}, id="repo-no-owner"),
        pytest.param({"repo": "KubeCoderApp/Kube/Coder"}, id="repo-two-slashes"),
        # V02: a run takes no environment and no session control.
        pytest.param({"envId": ALPHA}, id="env-id"),
        pytest.param({"sessionName": "claude-1"}, id="session-name"),
        pytest.param({"webhookUrl": ""}, id="webhook-empty"),
        pytest.param({"webhookUrl": "ftp://hooks.example/x"}, id="webhook-not-http"),
        pytest.param({"webhookUrl": "/prompt-runs"}, id="webhook-relative"),
        pytest.param({"webhookUrl": "hooks.example/x"}, id="webhook-no-scheme"),
        pytest.param({"webhookUrl": "http://"}, id="webhook-no-host"),
    ],
)
def test_a_request_that_breaks_a_rule_is_refused_and_starts_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    fields: dict[str, Any],
) -> None:
    client = TestClient(create_app(make_context(config, settings, metadata_store)))

    response = client.post("/prompt-runs", headers=BOT, json={**BODY, **fields})

    assert response.status_code == 422, response.text
    assert response.json()["type"] == "validation-error"
    assert StandaloneRunStore(metadata_store.root).in_flight() == []


def test_a_prompt_at_the_cap_is_taken(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Without the lifespan no boot pass runs, so the run stays in flight.
    client = TestClient(create_app(make_context(config, settings, metadata_store)))

    response = client.post(
        "/prompt-runs", headers=BOT, json={**BODY, "prompt": "x" * MAX_PROMPT_LENGTH}
    )

    assert response.status_code == 202, response.text
    [run] = StandaloneRunStore(metadata_store.root).in_flight()
    assert run.run_id == response.json()["runId"]


# --- a controller restart -------------------------------------------------------------------------


def test_a_lost_run_gets_its_session_ended_and_the_env_it_started_stopped_and_held_meanwhile(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12: a crash leaves the run's pod and session alive. The next controller ends the session and
    # gives the environment the run started its guarded stop, holding it from every run — a timer
    # run and a standalone run asked for before the boot pass alike, which wait for it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, running=False)
    timer = h.create(cron="0 3 * * *")
    receiver = Receiver(h)
    service = _service(h, receiver=receiver)
    h.streams.default = [HANG]

    async def crash() -> str:
        run_id = await service.start(_request(webhookUrl=HOOK))
        await _until(lambda: len(h.worker.sent) == 1)
        await service.stop()  # the run dies with its controller
        return run_id

    lost_id = asyncio.run(crash())
    [lost] = _in_flight(h)
    assert (lost.run_id, lost.env_id, lost.session_name) == (lost_id, BETA, "claude-1")
    assert lost.started_environment is True
    assert h.stopped == []

    h.streams.default = [result_frame()]
    h.settle_gate = Gate()
    timers, scheduler = h.restarted(recovered=False)
    runner = scheduler._runner
    restarted = _service(h, runner, receiver)

    async def boot() -> None:
        await scheduler.run_now(timer.timer_id)
        await restarted.start(_request())
        await asyncio.sleep(0.05)
        assert h.worker.calls[-1] == ("send", BETA, "claude-1")  # nothing since the crash
        await runner.recover(scheduler.recover, restarted.recover)
        await asyncio.gather(*scheduler._runs)
        runs = [t for t in restarted._tasks if not t.get_name().startswith("prompt-run-stop-")]
        await asyncio.gather(*runs)
        assert h.stopped == []
        assert h.settle_gate is not None
        h.settle_gate.open()
        await asyncio.gather(*restarted._tasks)

    asyncio.run(boot())

    failure = timers.get(timer.timer_id).last_failure
    assert failure is not None
    assert failure.reason is TimerFailureReason.in_use
    assert failure.judged == [
        TimerJudgedEnvironment(env_id=BETA, detail=f"taken by the run of prompt run {lost_id}")
    ]
    assert len(h.worker.created) == 1
    assert ("stop", BETA, "claude-1") in h.worker.calls
    assert h.stopped == [BETA]
    assert _in_flight(h) == []
    # Nothing is delivered for the lost run, though it was asked for with a webhook.
    assert receiver.bodies == []


def test_a_lost_run_in_an_env_it_only_picked_ends_its_session_and_leaves_the_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12: an environment the run did not start is not the run's to stop; a run lost before it
    # reached any environment has nothing to clean up. Either way its record goes.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    store = StandaloneRunStore(metadata_store.root)
    store.write(
        StoredRun(run_id="aa", repo=REPO, asked_at=NOW, env_id=ALPHA, session_name="claude-7")
    )
    store.write(StoredRun(run_id="bb", repo=REPO, asked_at=NOW))
    service = _service(h)

    stops = asyncio.run(service.recover())

    assert stops == []
    assert h.worker.calls == [("stop", ALPHA, "claude-7")]
    assert h.stopped == []
    assert _in_flight(h) == []
    # The pass runs once: the records it read are gone, and it does not read the share again.
    assert asyncio.run(service.recover()) == []
    assert len(h.worker.calls) == 1


def test_the_lifespan_stops_the_standalone_runs_on_shutdown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12: a run cancelled at shutdown keeps its in-flight record for the next controller's pass.
    context = make_context(config, settings, metadata_store)
    stopped: list[bool] = []

    async def stop() -> None:
        stopped.append(True)

    context.standalone_runs.stop = stop  # type: ignore[method-assign]
    with parked_watch(context.watch), TestClient(create_app(context)):
        assert stopped == []
    assert stopped == [True]
