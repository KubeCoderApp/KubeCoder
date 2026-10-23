"""The prompt run (slice 237): one prompt as one headless turn in the first available environment of
a project — the mechanism timers run through, driven here with no timer at all.

The harness is ``test_timer_scheduler.py``'s: the worker faked at the session service's seam, and a
start faked at ``EnvironmentService.start`` and its wait. What a timer makes of a run — ``running``,
its records, the boot pass — and the run's every ending are tested there, through the timer.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import httpx
import pytest

from kubecoder_contracts import (
    HeadlessCreateRequest,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerJudgedEnvironment,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.prompt_run import (
    PromptRunner,
    RunEnd,
    RunFailure,
    RunReached,
    RunRequest,
    RunSuccess,
)

from .test_timer_scheduler import (
    ALPHA,
    BETA,
    HANG,
    NOW,
    REPO,
    Gate,
    Harness,
    _until,
    log_frame,
    make_harness,
    message_frame,
    result_frame,
)

REQUEST = RunRequest(
    repo=REPO,
    prompt="Triage the board.",
    model="opus",
    reasoning_effort="high",
    scheduled_timer=None,
)


async def _nothing(_reached: RunReached) -> None:
    return None


async def _run(runner: PromptRunner, label: str = "probe") -> tuple[RunEnd, list[RunReached]]:
    """``REQUEST`` run to its end, and every report it made."""
    reached: list[RunReached] = []

    async def report(now: RunReached) -> None:
        reached.append(now)

    return await runner.run(REQUEST, label, report), reached


def test_a_run_needs_no_timer_and_hands_back_its_conversation_id_and_whole_log(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V07: the run takes a repo, a prompt, a model and a reasoning effort, and reports how
    # far it got. Just before it ends the session it reads the conversation id and the condensed
    # log — every line, neither head nor tail — as the worker returns it.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    lines = [f"line {n}" for n in range(5000)]
    h.worker.logs["claude-1"] = lines
    h.worker.conversations["claude-1"] = "0f5c2a9e"
    h.streams.default = [result_frame("All done.")]

    end, reached = asyncio.run(_run(h.new_runner()))

    assert end == RunSuccess(
        ended_at=NOW,
        env_id=ALPHA,
        session_name="claude-1",
        result="All done.",
        conversation_id="0f5c2a9e",
        log=lines,
    )
    assert reached == [RunReached(ALPHA, False, None), RunReached(ALPHA, False, "claude-1")]
    assert h.worker.created == [
        (ALPHA, HeadlessCreateRequest(model="opus", reasoning_effort="high"))
    ]
    assert h.worker.ops(ALPHA) == ["list", "create", "send", "status", "log", "stop"]
    assert h.worker.log_reads == [("claude-1", None, None)]
    assert h.context.timers.list() == []


def test_a_run_reports_the_environment_it_started_and_stops_it_after(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store)
    h.add_env(BETA, name="beta", running=False)

    end, reached = asyncio.run(_run(h.new_runner()))

    assert isinstance(end, RunSuccess)
    assert end.env_id == BETA
    assert reached == [RunReached(BETA, True, None), RunReached(BETA, True, "claude-1")]
    assert h.started == [BETA]
    assert h.stopped == [BETA]


def test_a_run_that_reaches_no_session_reads_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D268: a project with no environment is a skip, never a wait.
    h = make_harness(config, settings, metadata_store)

    end, reached = asyncio.run(_run(h.new_runner()))

    assert end == RunFailure(ended_at=NOW, reason=TimerFailureReason.no_environment)
    assert end.outcome is TimerFailureOutcome.skipped
    assert reached == []


@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_a_project_whose_only_environments_are_managed_has_no_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, running: bool
) -> None:
    # Slice 250 (D2): a managed environment is not a candidate at all — not picked, not started,
    # not judged — so the project reads as one with none.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, managed_by="pilot", running=running)

    end, reached = asyncio.run(_run(h.new_runner()))

    assert end == RunFailure(ended_at=NOW, reason=TimerFailureReason.no_environment)
    assert reached == []
    assert h.started == []
    assert h.worker.ops(ALPHA) == []


def test_a_managed_environment_first_in_order_is_passed_over_for_an_unmanaged_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The managed env sorts first and is available; the run takes the unmanaged one after it and
    # names no managed env among the environments it judged.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA, name="a", managed_by="pilot")
    h.add_env(BETA, name="b", running=False)

    end, _reached = asyncio.run(_run(h.new_runner()))

    assert isinstance(end, RunSuccess)
    assert end.env_id == BETA
    assert h.started == [BETA]
    assert h.worker.ops(ALPHA) == []


def test_two_runs_never_share_an_environment_and_the_skip_names_the_holder(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    gate = Gate()
    h.streams.default = [gate, result_frame()]
    runner = h.new_runner()

    async def scenario() -> tuple[RunEnd, RunEnd]:
        first = asyncio.create_task(runner.run(REQUEST, "the first", _nothing))
        await _until(lambda: len(h.worker.sent) == 1)
        second = await runner.run(REQUEST, "the second", _nothing)
        gate.open()
        return await first, second

    first, second = asyncio.run(scenario())

    assert isinstance(first, RunSuccess)
    assert second == RunFailure(
        ended_at=NOW,
        reason=TimerFailureReason.in_use,
        judged=[TimerJudgedEnvironment(env_id=ALPHA, detail="taken by the run of the first")],
    )


def _fail_read(h: Harness, read: str, fault: str) -> None:
    """Make the run's ``read`` (``status`` or ``log``) fail: refused by the worker, or raising an
    error the session service does not map."""
    if fault == "refused":
        h.worker.fail_on.add(read)
        return

    async def broken(*_args: object) -> None:
        raise RuntimeError(f"the {read} read broke")

    attribute = "status" if read == "status" else "get_log"
    setattr(h.sessions, attribute, broken)


@pytest.mark.parametrize("turn", ["success", "turn-error", "timeout"])
@pytest.mark.parametrize("fault", ["refused", "raised"])
@pytest.mark.parametrize("read", ["status", "log"])
def test_a_read_that_fails_leaves_its_value_absent_and_the_ending_as_it_was(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    turn: str,
    fault: str,
    read: str,
) -> None:
    # V13: both reads are best effort. One that fails leaves its value None, the other is still
    # read, the session is still ended, and the outcome and its reason are the ones the turn gave.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    if turn == "timeout":
        h.streams.default = [HANG]
    elif turn == "turn-error":
        h.streams.default = [result_frame("It broke.", is_error=True)]
    _fail_read(h, read, fault)

    end, _reached = asyncio.run(_run(h.new_runner(timedelta(milliseconds=50))))

    conversation_id = None if read == "status" else "claude-1-conversation"
    log = None if read == "log" else ["the log of claude-1"]
    if turn == "success":
        assert end == RunSuccess(
            ended_at=NOW,
            env_id=ALPHA,
            session_name="claude-1",
            result="done",
            conversation_id=conversation_id,
            log=log,
        )
    else:
        assert end == RunFailure(
            ended_at=NOW,
            reason=(
                TimerFailureReason.turn_error
                if turn == "turn-error"
                else TimerFailureReason.timeout
            ),
            env_id=ALPHA,
            session_name="claude-1",
            result="It broke." if turn == "turn-error" else None,
            conversation_id=conversation_id,
            log=log,
        )
    assert h.worker.ops(ALPHA)[-1] == "stop"


def test_a_report_that_raises_is_a_run_that_raises_and_the_run_ends_what_it_began(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The owner's write of how far the run got is part of the run: the run reads and ends the
    # session it created, and ends controller-error with what it reached.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)

    async def report(now: RunReached) -> None:
        if now.session_name is not None:
            raise OSError("the share refused the write")

    end = asyncio.run(h.new_runner().run(REQUEST, "probe", report))

    assert end == RunFailure(
        ended_at=NOW,
        reason=TimerFailureReason.controller_error,
        env_id=ALPHA,
        session_name="claude-1",
        conversation_id="claude-1-conversation",
        log=["the log of claude-1"],
    )
    assert h.worker.ops(ALPHA) == ["list", "create", "status", "log", "stop"]


def test_a_prompt_run_that_raises_on_a_stale_lease_still_stops_it_on_the_leases_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 240 (V07 / V20): a run with no timer of its own that meets a lease an earlier stop
    # failed to free stops it — on the raised-run path too — and records on the lease's timer.
    h = make_harness(config, settings, metadata_store)
    owner = h.create(cron="0 3 * * *")
    h.add_env(ALPHA, lease=owner.timer_id)
    h.settles = []

    async def report(now: RunReached) -> None:
        if now.session_name is not None:
            raise OSError("the share refused the write")

    end = asyncio.run(h.new_runner().run(REQUEST, "probe", report))

    assert isinstance(end, RunFailure)
    assert end.reason is TimerFailureReason.controller_error
    assert h.stopped == [ALPHA]
    assert h.timer(owner.timer_id).last_forced_stop == TimerForcedStop(
        stopped_at=NOW, env_id=ALPHA, sessions_ended=[]
    )


def test_no_run_picks_before_the_boot_pass_which_runs_every_owners_pass_in_turn(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # V12: each owner's pass over its lost runs claims what they started, so a run asked for
    # earlier waits for every pass. A pass that raises holds back neither the next pass nor the
    # runs.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    runner = h.new_runner(recovered=False)
    passes: list[str] = []

    async def first() -> None:
        passes.append("first")
        raise RuntimeError("the pass broke")

    async def second() -> None:
        passes.append("second")

    async def scenario() -> RunEnd:
        run = asyncio.create_task(_run(runner))
        await asyncio.sleep(0.05)
        assert h.worker.calls == []
        await runner.recover(first, second)
        end, _reached = await run
        return end

    with caplog.at_level(logging.ERROR):
        end = asyncio.run(scenario())

    assert passes == ["first", "second"]
    assert isinstance(end, RunSuccess)
    [raised] = [r for r in caplog.records if r.exc_info]
    assert raised.getMessage() == "a boot pass over lost runs raised"


def test_a_stream_that_drops_after_a_message_reopens_past_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V24: a message frame's offset is a reconnect cursor like a log frame's, so the reopened
    # stream starts after the last frame of either kind.
    h = make_harness(config, settings, metadata_store)
    h.add_env(ALPHA)
    h.streams.script = [
        [log_frame("[tool] Bash", 12), message_frame("Halfway there.", 40)],
        [message_frame("Still going.", 75), httpx.ReadTimeout("quiet")],
        [message_frame("Finally.", 98, final=True), result_frame("Finally.")],
    ]

    end, _reached = asyncio.run(_run(h.new_runner()))

    assert [offset for _name, _wait, offset in h.streams.opened] == [None, 40, 75]
    assert isinstance(end, RunSuccess)
    assert end.result == "Finally."
