"""The ① wait (slice 216) — :class:`EnvWaitService`.

The route-level assertions live in ``test_api.py``; the predicate itself, the bring-up anchor and
what an expired budget answers are here, one layer down where a publish can be driven by hand.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from kubecoder_contracts import (
    Capabilities,
    CapacityExemptCapability,
    CodeTunnelCapability,
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    Endpoints,
    Environment,
    EnvMode,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
    FleetAdminCapability,
    GithubCapability,
    GithubLevel,
    SambaCapability,
    SetupStatus,
    SetupStep,
    SetupStepStatus,
    SshdCapability,
    Storage,
)
from kubecoder_controller.env_state_stream import EnvStateHub
from kubecoder_controller.env_wait import MAX_WAIT_MS, EnvWaitService, resolve_wait_ms

ENV_ID = "pvginkel-da-abc"

# Long enough that a test asserting the wait HOLDS never races the machinery it is holding on, and
# never reached by one asserting it answers.
BUDGET_MS = 30_000

# What the worker reports once its advisory sequence is over — the blob every projection of a
# settled env carries, and the half `setupRunning` cannot carry alone (it is presence-derived, so an
# env the controller holds no worker status for reads false).
_SETUP_DONE = SetupStatus(
    overall=SetupStepStatus.succeeded,
    steps=[
        SetupStep(name="apt-update", command="apt-get update", status=SetupStepStatus.succeeded)
    ],
)


def _env(
    *,
    status: EnvStatus = EnvStatus.running,
    setup: SetupStatus | None = _SETUP_DONE,
    setup_running: bool = False,
) -> Environment:
    return Environment(
        env_id=ENV_ID,
        repo="pvginkel/DesignAssistant",
        repos=[
            DeclaredRepo(
                url="https://github.com/pvginkel/DesignAssistant.git",
                dir="/work/DesignAssistant",
                shared=False,
                ref=None,
            )
        ],
        profile="claude-dev",
        status=status,
        mode=EnvMode.normal,
        setup=setup,
        setup_running=setup_running,
        capabilities=Capabilities(
            capacity_exempt=CapacityExemptCapability(enabled=False),
            code_tunnel=CodeTunnelCapability(enabled=True, auto_start=False, state="inactive"),
            editor=EditorCapability(
                state=EditorCapabilityState.none,
                address=None,
                base_path=f"/code/{ENV_ID}",
                opens=None,
            ),
            fleet_admin=FleetAdminCapability(enabled=False),
            github=GithubCapability(level=GithubLevel.rw),
            samba=SambaCapability(enabled=False),
            sshd=SshdCapability(enabled=False),
        ),
        endpoints=Endpoints(host=f"{ENV_ID}.home", dns_name=f"{ENV_ID}.home"),
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zpool-dev/{ENV_ID}"),
        created_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        last_env_activity=None,
        managed_by=None,
    )


def _refuse(_env_id: str) -> Environment | None:
    raise AssertionError("the wait read the store when the hub already held a projection")


def _unprojectable(_env_id: str) -> Environment | None:
    return None


async def _attached(hub: EnvStateHub) -> None:
    """Yield until the wait's subscriber is registered — its attach runs off-thread, so a test that
    publishes before it lands would be publishing to nobody."""
    for _ in range(400):
        if hub._subs:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the wait never attached")


def test_no_wait_answers_the_callers_own_snapshot() -> None:
    # `wait=none` is every route's behaviour before this existed: the caller's own snapshot, and no
    # subscription at all — an operator starting an env by hand does not get a call that sits there.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        waiter = EnvWaitService(hub, lambda _env_id: True, _unprojectable)
        held = await waiter.hold(
            ENV_ID, _env(status=EnvStatus.starting), EnvWait.none, BUDGET_MS, anchored=True
        )
        assert held.env.status == EnvStatus.starting
        assert held.outcome is None  # nothing was asked, so there is nothing to report
        assert hub._subs == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("wait", [EnvWait.ready, EnvWait.settled])
def test_a_running_settled_env_answers_at_once(wait: EnvWait) -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), wait, BUDGET_MS, anchored=False)
        assert held.env.status == EnvStatus.running
        assert held.outcome is EnvWaitOutcome.answered
        assert hub._subs == {}  # the wait detaches whatever ends it

    asyncio.run(scenario())


def test_ready_answers_a_running_env_whose_setup_is_still_going() -> None:
    # The two levels are not the same predicate: `ready` is the worker-proxied gate opening, which
    # is the moment a session can start — it does not wait out the advisory setup sequence.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(setup_running=True))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.ready, BUDGET_MS, anchored=False)
        assert held.env.setup_running is True
        assert held.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_settled_holds_until_the_setup_sequence_finishes() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(setup_running=True))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = asyncio.create_task(
            waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=False)
        )
        await _attached(hub)
        assert not held.done()
        hub.publish(ENV_ID, _env(setup_running=False))
        answered = await held
        assert answered.env.setup_running is False
        assert answered.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_settled_is_not_satisfied_before_the_workers_setup_has_been_heard_from() -> None:
    # Every bring-up's first `running` projection carries `setupRunning` false structurally: the pod
    # is Ready (advisory setup never gates readiness) while the controller still holds no worker
    # status for the env, and the flag is presence-derived. Reading it alone collapses `settled`
    # into `ready` on every bring-up and answers a caller that then drives an env mid-setup.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(setup=None))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = asyncio.create_task(
            waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=False)
        )
        await _attached(hub)
        await asyncio.sleep(0.02)
        assert not held.done()
        # The worker's status lands: the sequence ran and claims it is over.
        hub.publish(ENV_ID, _env())
        assert (await held).env.setup is not None

    asyncio.run(scenario())


def test_ready_answers_a_running_env_the_worker_has_not_reported_setup_for() -> None:
    # The same projection `settled` refuses: `ready` is the worker-proxied gate opening, and it is
    # open — nothing about the advisory sequence gates it.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(setup=None))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.ready, BUDGET_MS, anchored=False)
        assert held.env.status == EnvStatus.running

    asyncio.run(scenario())


def test_a_starting_env_is_answered_by_the_state_that_makes_it_running() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=EnvStatus.starting))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = asyncio.create_task(
            waiter.hold(ENV_ID, _env(), EnvWait.ready, BUDGET_MS, anchored=False)
        )
        await _attached(hub)
        assert not held.done()
        hub.publish(ENV_ID, _env(status=EnvStatus.running))
        assert (await held).env.status == EnvStatus.running

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [EnvStatus.error, EnvStatus.stopped, EnvStatus.deleting])
def test_an_env_nothing_is_coming_to_answers_at_once(status: EnvStatus) -> None:
    # No errored, stopped or deleting env comes up without a new op — a deleting one is forgotten
    # when its teardown ends, so no projection would ever follow — so parking the caller's whole
    # budget to answer "not ready" is exactly the graceless outcome the wait exists to remove.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=status))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=False)
        assert held.env.status == status
        # Answered, not expired: the wait ended on the env, which a caller maps to a failure.
        assert held.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_an_expired_budget_answers_the_snapshot_with_the_predicate_unmet() -> None:
    # An answer, never an error: the caller re-polls, it does not enter a failure path.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=EnvStatus.starting))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.ready, 20, anchored=False)
        assert held.env.status == EnvStatus.starting
        assert held.outcome is EnvWaitOutcome.not_answered
        assert hub._subs == {}

    asyncio.run(scenario())


def test_an_anchored_wait_is_not_satisfied_by_the_pre_bring_up_snapshot() -> None:
    # The restart shape: the pre-bring-up snapshot reads `running` with `setupRunning` false — both
    # predicates — while the old pod is only being deleted. Answering from it would hand the caller
    # the `409 conflict, "environment is not running"` the wait was asked for to avoid.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        pending = {"job": True}
        waiter = EnvWaitService(hub, lambda _env_id: pending["job"], _unprojectable)
        held = asyncio.create_task(
            waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=True)
        )
        await _attached(hub)
        await asyncio.sleep(0.02)
        assert not held.done()
        # The bring-up ran and published nothing new (a kept, already-Ready pod), so the gate's own
        # `on_settled` poke — carried by the reconciler — is the whole wake.
        pending["job"] = False
        hub.poke(ENV_ID)
        answered = await held
        assert answered.env.status == EnvStatus.running
        assert answered.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_an_anchored_wait_is_not_answered_by_the_stopped_moment_a_restart_passes_through() -> None:
    # `stopped` answers at once — which is only honest behind the anchor: restart's own stop → start
    # passes through a moment that reads exactly that, and answering from it would report an env
    # coming back up as one that is down.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=EnvStatus.stopped))
        pending = {"job": True}
        waiter = EnvWaitService(hub, lambda _env_id: pending["job"], _unprojectable)
        held = asyncio.create_task(
            waiter.hold(ENV_ID, _env(), EnvWait.ready, BUDGET_MS, anchored=True)
        )
        await _attached(hub)
        await asyncio.sleep(0.02)
        assert not held.done()

        pending["job"] = False
        hub.publish(ENV_ID, _env(status=EnvStatus.running))
        assert (await held).env.status == EnvStatus.running

    asyncio.run(scenario())


def test_an_anchored_wait_that_expires_before_the_bring_up_is_not_answered() -> None:
    # What the reply's snapshot cannot say on its own: restart's pre-bring-up snapshot reads
    # `running` with setup over — exactly what an answered wait carries — so only the anchor's
    # verdict tells a caller its budget ran out before the new pod existed.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        waiter = EnvWaitService(hub, lambda _env_id: True, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.settled, 20, anchored=True)
        assert held.env.status == EnvStatus.running
        assert held.outcome is EnvWaitOutcome.not_answered

    asyncio.run(scenario())


def test_an_anchored_wait_that_expires_on_the_stopped_moment_is_not_answered() -> None:
    # Restart's stop → start moment reads `stopped`, which a wait otherwise answers at once;
    # expiring on it is still a budget run out, not an env that is down.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env(status=EnvStatus.stopped))
        waiter = EnvWaitService(hub, lambda _env_id: True, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.ready, 20, anchored=True)
        assert held.env.status == EnvStatus.stopped
        assert held.outcome is EnvWaitOutcome.not_answered

    asyncio.run(scenario())


def test_an_expired_hold_is_judged_on_the_snapshot_it_answers_with() -> None:
    # The outcome is true of the snapshot the reply carries, however the hold ended: a bring-up that
    # finished with no wake before the deadline leaves a snapshot that satisfies the wait.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        pending = {"job": True}
        waiter = EnvWaitService(hub, lambda _env_id: pending["job"], _unprojectable)
        held = asyncio.create_task(waiter.hold(ENV_ID, _env(), EnvWait.ready, 50, anchored=True))
        await _attached(hub)
        pending["job"] = False
        answered = await held
        assert answered.env.status == EnvStatus.running
        assert answered.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_an_unanchored_wait_ignores_the_lifecycle_gate() -> None:
    # `get` scheduled no bring-up of its own, so a job somebody else's call started must not hold
    # its caller: it reads the predicate directly.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env())
        waiter = EnvWaitService(hub, lambda _env_id: True, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=False)
        assert held.env.status == EnvStatus.running
        assert held.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_an_env_that_stopped_projecting_answers_the_pre_wait_snapshot() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(lambda _env_id: None)
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(
            ENV_ID, _env(status=EnvStatus.deleting), EnvWait.ready, BUDGET_MS, anchored=False
        )
        assert held.env.status == EnvStatus.deleting
        # A snapshot that predates the wait answers nothing, whatever it reads.
        assert held.outcome is EnvWaitOutcome.not_answered
        assert hub._subs == {}

    asyncio.run(scenario())


_HANDED_OVER = datetime(2026, 9, 8, 9, 0, tzinfo=UTC)
_READ_NOW = datetime(2026, 9, 8, 19, 0, tzinfo=UTC)


@pytest.mark.parametrize("anchored", [False, True])
def test_a_held_reply_reads_last_env_activity_at_the_reply(anchored: bool) -> None:
    # The hub keeps an in-use env's frame at the instant it was handed over (slice 243). The reply
    # carries the field a read at the reply answers, and the rest of the frame that answered.
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env().model_copy(update={"last_env_activity": _HANDED_OVER}))
        read = _env(setup_running=True).model_copy(update={"last_env_activity": _READ_NOW})
        waiter = EnvWaitService(hub, lambda _env_id: False, lambda _env_id: read)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.settled, BUDGET_MS, anchored=anchored)
        assert held.env.last_env_activity == _READ_NOW
        assert held.env.setup_running is False
        assert held.outcome is EnvWaitOutcome.answered

    asyncio.run(scenario())


def test_an_expired_hold_reads_last_env_activity_at_the_reply() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        frame = _env(setup_running=True).model_copy(update={"last_env_activity": _HANDED_OVER})
        hub.publish(ENV_ID, frame)
        read = frame.model_copy(update={"last_env_activity": _READ_NOW})
        waiter = EnvWaitService(hub, lambda _env_id: False, lambda _env_id: read)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.settled, 50, anchored=False)
        assert held.env.last_env_activity == _READ_NOW
        assert held.outcome is EnvWaitOutcome.not_answered

    asyncio.run(scenario())


def test_a_held_reply_keeps_the_frames_activity_when_the_env_no_longer_projects() -> None:
    async def scenario() -> None:
        hub = EnvStateHub(_refuse)
        hub.publish(ENV_ID, _env().model_copy(update={"last_env_activity": _HANDED_OVER}))
        waiter = EnvWaitService(hub, lambda _env_id: False, _unprojectable)
        held = await waiter.hold(ENV_ID, _env(), EnvWait.ready, BUDGET_MS, anchored=False)
        assert held.env.last_env_activity == _HANDED_OVER

    asyncio.run(scenario())


def test_an_over_long_budget_is_clamped_rather_than_refused() -> None:
    # A caller that asks for more than ① holds must get the graceful predicate-unmet snapshot at the
    # cap, not a 422 and not a client-side abort — the ceiling is on ① because the bot, the desktop
    # extension and external MCP clients reach these routes too, bound by no adapter's clamp.
    assert resolve_wait_ms(6 * 60 * 60 * 1000) == MAX_WAIT_MS
    assert resolve_wait_ms(MAX_WAIT_MS) == MAX_WAIT_MS
    assert resolve_wait_ms(1_000) == 1_000
