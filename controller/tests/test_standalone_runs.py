"""Standalone prompt runs (slice 237): one prompt asked for through ``POST /prompt-runs`` and run
as a timer's run is, with no timer around it — and the cleanup a controller restart owes one.

The harness is ``test_timer_scheduler.py``'s: the worker faked at the session service's seam, and a
start faked at ``EnvironmentService.start`` and its wait. The run's every ending is the runner's
(``test_prompt_run.py``) and the timers' (``test_timer_scheduler.py``); here is what a standalone
run adds around it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CreatePromptRunRequest,
    HeadlessCreateRequest,
    TimerFailureReason,
    TimerJudgedEnvironment,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.prompt_run import PromptRunner
from kubecoder_controller.standalone_run_store import StandaloneRunStore, StoredRun
from kubecoder_controller.standalone_runs import StandaloneRunService
from kubecoder_controller.timers import MAX_PROMPT_LENGTH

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


def _service(h: Harness, runner: PromptRunner | None = None) -> StandaloneRunService:
    """A standalone run service over the share, on ``runner`` — else the one the harness's timers
    run on, so the two kinds share their claims."""
    return StandaloneRunService(
        StandaloneRunStore(h.context.metadata_store.root),
        runner or h.scheduler._runner,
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
    service = _service(h)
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
    assert h.worker.sent == [(ALPHA, "claude-1", "Triage the board.")]
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "status", "log", "stop"]
    assert _in_flight(h) == []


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


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"prompt": ""}, id="prompt-empty"),
        pytest.param({"prompt": " \n "}, id="prompt-blank"),
        pytest.param({"prompt": "x" * (MAX_PROMPT_LENGTH + 1)}, id="prompt-too-long"),
        pytest.param({"repo": "KubeCoder"}, id="repo-no-owner"),
        pytest.param({"repo": "pvginkel/Kube/Coder"}, id="repo-two-slashes"),
        # V02: a run takes no environment and no session control.
        pytest.param({"envId": ALPHA}, id="env-id"),
        pytest.param({"sessionName": "claude-1"}, id="session-name"),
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
    service = _service(h)
    h.streams.default = [HANG]

    async def crash() -> str:
        run_id = await service.start(_request())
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
    restarted = _service(h, runner)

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
