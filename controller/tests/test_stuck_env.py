"""The stuck-env pass + loop (slice 023, #60; CT-01/02/04/05/06) — and, since slice
082, the pod-alive backfill (CT-08) plus the pass's marker-aware split (CT-25/CT-26) of the same
"no pod, past grace" shape.

Since slice 163 (#633) the marker-present half of that split **starts the environment again**
instead of recording the departure: it is the node-roll shape (the drain takes the controller down
with the env pods, so nothing is awake to see them go), and the environments come back with no
operator action. The marker-absent half is unchanged, text and all.

All fake-only: env folders seeded via ``write_env`` with a crafted ``op_set_at``, pod presence
driven directly on the ``LiveCache``, and a DATETIME-returning fake clock for the grace seam.

CLOCK TIMEBASE: the stuck-env grace compare is ``clock() - op_set_at`` where ``op_set_at`` is a
wall-clock ``datetime``, so the injected clock returns a ``datetime`` — NOT ``test_watch.py``'s
``FakeClock`` (a float for the watch's monotonic staleness seam). ``test_watch.py`` is a
reference for the daemon-loop SHAPE only.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from kubecoder_contracts import EnvIssue, EnvStatus, IssueSeverity
from kubecoder_controller import naming
from kubecoder_controller.change_reconciler import ChangeReconciler
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import (
    DEPLOYMENT_ID_ANNOTATION,
    LABEL_ENV_ID,
    LABEL_MANAGED_BY,
    MANAGED_BY,
)
from kubecoder_controller.departure import departure_error
from kubecoder_controller.env_gate import JobKind
from kubecoder_controller.env_state_stream import EnvStateHub
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.pod_alive import PodAliveObserver
from kubecoder_controller.ready_watermark import ReadyWatermarkObserver
from kubecoder_controller.shutdown import ShutdownMark
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.store import EnvironmentStore
from kubecoder_controller.stuck_env import GRACE, StuckEnvLoop, StuckEnvService

from .conftest import (
    SAMPLE_DEPLOYMENT_ID,
    DeferredExecutor,
    FakeCoreV1,
    RecordingFleetHub,
    make_context,
    make_store,
    parked_watch,
    seed_pod,
    storage_aligned_config,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
BASE = datetime(2026, 6, 21, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    """A DATETIME-returning clock for the stuck-env grace seam (distinct from test_watch.py's
    float FakeClock — see the module docstring)."""

    def __init__(self, now: datetime = BASE) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _StubEnvService:
    """A light stand-in for ``EnvironmentService`` exposing only the three surfaces the pass uses:
    the read-only in-flight query, the delete-resume action and the bring-back start.
    ``job_in_flight`` returns whatever the test seeds in ``in_flight`` (default None → not in
    flight); ``resume_delete`` and ``start`` record the dispatched env-ids so a unit test can assert
    the pass dispatched without a real teardown or bring-up."""

    def __init__(self) -> None:
        self.resumed: list[str] = []
        self.started: list[str] = []
        self.in_flight: dict[str, JobKind | None] = {}

    def job_in_flight(self, env_id: str) -> JobKind | None:
        return self.in_flight.get(env_id)

    def resume_delete(self, env_id: str) -> None:
        self.resumed.append(env_id)

    def start(self, env_id: str) -> None:
        """Records the bring-back dispatch. It deliberately does NOT clear the pod-alive marker the
        real ``set_op`` clears — the tests that turn on that clear (the one-attempt rule) drive the
        wired services instead, where it really happens."""
        self.started.append(env_id)


def _build(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    core: FakeCoreV1 | None = None,
    shutdown: ShutdownMark | None = None,
) -> tuple[
    StuckEnvService, LiveCache, EnvironmentStore, RecordingFleetHub, FakeClock, _StubEnvService
]:
    """A StuckEnvService over real metadata store + cache + reconciler + storage with a recording
    fleet hub, a light env-service stub (records resume-delete dispatches), an injected datetime
    clock (defaults to BASE), and a fake apiserver the two backfills confirm against (seed pods into
    it with ``seed_pod``). ``shutdown`` defaults to a fresh, unmarked mark — the state of a
    process that has not been signalled."""
    core = core if core is not None else FakeCoreV1()
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    fleet = RecordingFleetHub(metadata_store.root)
    reconciler = ChangeReconciler(store, EnvStateHub(store.get), fleet)
    clock = FakeClock()
    storage = StorageManager(storage_aligned_config(config, metadata_store.root))
    env_service = _StubEnvService()
    # Both backfills confirm their observation against the apiserver, so the pass carries a
    # (fake) k8s client too. ``core`` is the same fake the caller seeds pods into via ``seed_pod``.
    k8s = K8sClient("kubecoder-prd", core, None)
    service = StuckEnvService(
        metadata_store,
        cache,
        reconciler,
        storage=storage,
        env_service=env_service,
        pod_alive=PodAliveObserver(metadata_store, cache, k8s),
        ready_watermark=ReadyWatermarkObserver(metadata_store, cache, k8s),
        shutdown=shutdown if shutdown is not None else ShutdownMark(),
        clock=clock,
    )
    return service, cache, store, fleet, clock, env_service


def _stamp_marker(store: MetadataStore, env_id: str, when: datetime) -> None:
    """The pod-alive marker as a **previous controller process** left it on the share: *under this
    very op, a pod was observed alive*. Nothing but ``set_op`` clears it, so a restart — or a node
    reboot — reads the record back exactly like this, and that is the state the boot pass judges
    from. Written directly because no process in the test ever observed that pod: it is gone."""
    store.write(store.read(env_id).model_copy(update={"pod_alive_at": when}))


def _ready_pod() -> LivePod:
    return LivePod(phase="Running", ready=True, node_name="srvk8s4")


def _cluster_pod(env_id: str) -> dict:
    """A healthy running pod as the cluster hands it to the watch resync (env-id labelled), so
    ``watch.start()`` warms it into the cache.

    It carries THIS deployment's stamp (slice 083): the boot upgrade roll shares the lifespan with
    the stuck-env kick, and an unstamped pod reads as stale to it — so a pod-less stamp would have
    these stuck-env tests silently exercising a mass roll instead of the pass."""
    return {
        "metadata": {
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
            "annotations": {DEPLOYMENT_ID_ANNOTATION: SAMPLE_DEPLOYMENT_ID},
        },
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
        "spec": {"node_name": "srvk8s4"},
    }


# --- TS-01: detection + record-error ---------------------------------------------------


def test_within_grace_is_not_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-01: op=start, no pod, no error, op_set_at exactly GRACE-1s old → NOT stuck.
    service, _cache, store, fleet, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-grace",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE - 1),
    )

    service.run_pass()

    assert metadata_store.read("env-grace").issues == []
    assert store.get("env-grace").status == EnvStatus.starting
    assert fleet.errored() == set()


def test_at_grace_boundary_is_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-02: op=start, no pod, no error, op_set_at exactly GRACE old (boundary) → stuck.
    service, _cache, store, _emitter, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-boundary",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE),
    )

    assert store.get("env-boundary").status == EnvStatus.starting  # before the pass
    service.run_pass()

    assert metadata_store.read("env-boundary").has_error
    assert store.get("env-boundary").status == EnvStatus.error  # after the pass


def test_create_past_grace_records_an_honest_no_pod_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-03 / CT-26 (slice 082): op=create, no pod, no error, NO pod-alive marker, past grace →
    # an error is recorded, the env derives error, status_reason carries the detail and an
    # environment.error emits. The text must be HONEST about what the pass cannot know: this shape
    # is produced BOTH by a bring-up that died before the pod-create AND by a pod that departed
    # before this controller ever observed it alive — so it asserts NEITHER "the controller
    # restarted" NOR "the pod was never created" as fact, and it is not the departure text either.
    #
    # CT-26a (task 04a): and it stops at what the pass CHECKS. It reads metadata.json and the live
    # pod cache — nothing else — so it may claim nothing about the env's OBJECTS, and (see CT-26b)
    # nothing about whether a BRING-UP IS RUNNING for the env. The assertions are on the claims the
    # operator would read, not on the prose.
    service, _cache, store, fleet, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-create",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 120),
    )
    assert metadata_store.read("env-create").pod_alive_at is None  # never observed alive

    service.run_pass()

    meta = metadata_store.read("env-create")
    assert meta.has_error
    assert meta.latest_error.severity is IssueSeverity.error
    # not the departure incident
    assert meta.latest_error != departure_error(meta.latest_error.time)
    text = f"{meta.latest_error.title} {meta.latest_error.detail}".lower()
    assert "controller restarted" not in text  # the claim the old text made as fact
    assert "never created" not in text and "was never" not in text  # ditto
    assert "objects" not in text  # never checked: only metadata.json + the pod cache are read
    assert "no bring-up" not in text  # cannot be known: a QUEUED bring-up is invisible (CT-26b)
    assert "not running" not in text and "nothing is running" not in text  # ditto, any phrasing
    assert "told apart" not in text  # nor are the named histories claimed to be EXHAUSTIVE: a
    # queued bring-up (CT-26b) is none of them, so "which of these it is cannot be told apart"
    # would itself be a claim the pass cannot make.
    assert "may have" in text  # the possibilities are named as possibilities
    assert "retry" in text  # and it points at the action the operator has
    env = store.get("env-create")
    assert env.status == EnvStatus.error
    assert env.status_reason == meta.latest_error.detail
    assert fleet.errored() == {"env-create"}


def test_a_queued_bringup_past_grace_is_not_told_that_no_bringup_is_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-26b (slice 082, task 04a): the shape that makes "no bring-up is running for it" a LIE,
    # driven end-to-end through the wired services. The job slot is acquired on the WORKER thread
    # (INVARIANT.md, "the job slot is defence-in-depth"), so between executor.submit and a pool
    # thread picking the work up — four bring-up workers, and a cold clone runs for minutes —
    # job_in_flight reports NOTHING in flight, for an unbounded time, while op_set_at was stamped at
    # submit. DeferredExecutor IS that window (InlineExecutor runs the bring-up inside submit and
    # cannot express it).
    #
    # The pass STILL records the error here — unchanged and correct: the grace makes the shape
    # rare, and the bring-up clears the whole stored issue list at the top of its own execution, so
    # an entry appended in this queued window does not outlive the attempt it was wrong about
    # (asserted at the bottom). What must not happen is the TEXT telling the operator, as fact,
    # that no bring-up is running for their env while their clone sits in the queue.
    env_id = "pvginkel-da-queued"
    executor = DeferredExecutor()
    clock = FakeClock()
    context = make_context(
        config,
        settings,
        metadata_store,
        core_v1=FakeCoreV1(),
        executor=executor,
        stuck_env_clock=clock,
    )
    # a stopped env (no pod, no error) — its Start proceeds and is merely QUEUED behind the executor
    write_env(metadata_store, env_id, REPO, op=EnvOp.stop, manifest={"cwd": "DesignAssistant"})

    context.env_service.start(env_id)

    assert context.env_service.job_in_flight(env_id) is None  # queued: the slot is NOT held
    assert context.cache.get_pod(env_id) is None  # and no pod exists yet
    queued = metadata_store.read(env_id)
    assert queued.op is EnvOp.start and queued.issues == [] and queued.pod_alive_at is None
    # …and the bring-up is still sitting in the queue when the grace window elapses.
    clock.now = queued.op_set_at + timedelta(seconds=GRACE + 60)

    context.stuck_env.run_pass()

    error = metadata_store.read(env_id).latest_error
    assert error is not None  # the error IS recorded — that behaviour is unchanged
    text = f"{error.title} {error.detail}".lower()
    assert "no bring-up" not in text  # THE claim it cannot make: this env's bring-up is QUEUED
    assert "not running" not in text and "nothing is running" not in text
    assert "objects" not in text
    # For THIS env neither of the two original histories is true — nothing was interrupted and no
    # pod ever went away; its bring-up has simply not run yet. So the text must not present the
    # histories it names as the only ones there are.
    assert "told apart" not in text
    assert "may have" in text and "retry" in text  # possibilities + the action, as before

    executor.run_pending()  # the queued bring-up finally runs…

    assert metadata_store.read(env_id).issues == []  # …and clears the error: self-limiting


def test_marked_env_whose_pod_vanished_while_down_is_started_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-25 (slice 082), rewritten for slice 163: this is the same shape the departure-text
    # assertion used to pin — the post-restart departure the live detector CANNOT see (after a
    # restart the relist never sees the departed pod, so no DELETED is ever delivered) — and the
    # marker is still what tells the pass which incident it is looking at. What changed is the
    # verdict: the pass no longer records an error, it STARTS THE ENVIRONMENT AGAIN. A scheduled
    # node drain is exactly this shape (it evicts the controller along with the env pods), and the
    # operator's ask is that those environments come back on their own.
    #
    # The marker is set the real way — through the pass's own pod-alive observer, off a pod the fake
    # cluster really has (NOT by hand-writing metadata.json). Then the pod goes away unseen; the
    # backfill cannot clear or re-stamp it (there is no live pod in the cache for this env), so the
    # judgement branch reads the marker exactly as the restart left it on disk.
    core = FakeCoreV1()
    service, cache, store, fleet, _clock, env_service = _build(
        config, settings, metadata_store, core
    )
    write_env(
        metadata_store,
        "env-gone",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )  # up for a while: past grace already
    seed_pod(core, "env-gone")  # the pod the controller saw alive under this very op
    cache.set_pod("env-gone", _ready_pod())

    service.run_pass()  # observed alive → marker stamped; a running env is not stuck
    assert metadata_store.read("env-gone").pod_alive_at is not None
    assert metadata_store.read("env-gone").issues == []
    assert env_service.started == []

    # …the pod is then evicted while the controller is down. It is simply not there any more: no
    # event was ever delivered for it, and the restarted controller's relist never sees it.
    core.pods = []
    cache.set_pod("env-gone", None)
    fleet.published.clear()

    service.run_pass()

    assert env_service.started == ["env-gone"]  # brought back, with no operator action
    meta = metadata_store.read("env-gone")
    assert not meta.has_error  # and nothing is recorded on it: a re-drive is not a failure
    assert meta.issues == []
    assert store.get("env-gone").status != EnvStatus.error
    assert fleet.errored() == set()


def test_a_marked_env_the_pass_may_not_touch_is_not_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stuck predicate's exclusions are untouched by the re-drive — they are what decides WHICH
    # environments come back. Two markered envs the pass must leave alone: one that already carries
    # a recorded error (the operator's judgement, not the pass's — and the shape that keeps the
    # re-drive from thrashing), and one whose pod is alive right now (nothing departed).
    service, cache, store, fleet, _clock, env_service = _build(config, settings, metadata_store)
    for env_id in ("env-errored", "env-alive"):
        write_env(
            metadata_store,
            env_id,
            REPO,
            op=EnvOp.start,
            op_set_at=BASE - timedelta(seconds=GRACE + 600),
        )
        _stamp_marker(metadata_store, env_id, BASE - timedelta(seconds=GRACE + 300))
    metadata_store.append_issue(
        "env-errored", EnvIssue(severity=IssueSeverity.error, title="the environment has no pod")
    )
    cache.set_pod("env-alive", _ready_pod())

    service.run_pass()

    assert env_service.started == []
    assert store.get("env-alive").status != EnvStatus.error
    assert fleet.errored() == set()


def test_the_bring_back_is_one_attempt_and_the_next_pass_errors_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE ONE-ATTEMPT RULE, through the wired services — it rests entirely on the real ``set_op``,
    # which is the pod-alive marker's one clearer. Issuing the start erases the very evidence that
    # selected the env, so a bring-up that is then lost (another process death) reaches the next
    # pass marker-ABSENT and gets today's no-cause error rather than a second start. No counter, no
    # ledger, no attempted-at field holds this.
    #
    # DeferredExecutor is also what pins that the pass never WAITS for a pod: the start is
    # submitted and the pass returns, which is what keeps the boot kick as cheap as the walk (it
    # runs inside the lifespan, ahead of the socket bind).
    env_id = "pvginkel-da-rolled"
    executor = DeferredExecutor()
    clock = FakeClock()
    context = make_context(
        config,
        settings,
        metadata_store,
        core_v1=FakeCoreV1(),
        executor=executor,
        stuck_env_clock=clock,
    )
    write_env(
        metadata_store,
        env_id,
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, env_id, BASE - timedelta(seconds=GRACE + 300))

    context.stuck_env.run_pass()

    assert len(executor.pending) == 1  # submitted, NOT awaited — and no pod exists yet
    assert context.cache.get_pod(env_id) is None
    attempted = metadata_store.read(env_id)
    assert attempted.op is EnvOp.start and attempted.issues == []
    assert attempted.pod_alive_at is None  # set_op cleared it: nothing selects this env again

    # …and that bring-up is lost the same way the first one was, so the env is still pod-less when
    # the next pass runs, past a fresh grace window.
    executor.pending.clear()
    clock.now = attempted.op_set_at + timedelta(seconds=GRACE + 60)

    context.stuck_env.run_pass()

    assert executor.pending == []  # NOT started a second time
    error = metadata_store.read(env_id).latest_error
    assert error is not None
    text = f"{error.title} {error.detail}".lower()
    # The never-tried text, unchanged — Retry sentence and all. From here the pass genuinely cannot
    # know a start was ever issued (nothing records it), so claiming one would be exactly the kind
    # of unestablished assertion this text was written to avoid.
    assert "retry" in text and "may have" in text
    assert "brought back" not in text and "started the environment again" not in text
    assert context.store.get(env_id).status == EnvStatus.error


def test_a_bring_back_refused_at_the_cap_is_recorded_on_the_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The admission gate is untouched and keeps its current behaviour when it refuses — but an env
    # left pod-less under a bring-up op with NO recorded error is one this same pass picks up again
    # every 60 s, and one whose card says nothing. So the refusal is written as the bring-up op and
    # the error TOGETHER (the shape upgrade_roll._record_failure settled): the env derives `error`
    # and the existing loud environment.error fires.
    #
    # And this is the ONE error text that may say KubeCoder tried, because this is the one path that
    # knows it did: it names the attempt and the cause it was refused with, and never says Retry.
    env_id = "pvginkel-da-capped"
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(
        config,
        settings,
        metadata_store,
        core_v1=FakeCoreV1(),
        fleet_hub=fleet,
        stuck_env_clock=FakeClock(),
    )
    for i in range(2):  # SAMPLE_CONFIG caps srvk8s4 at 2 environments, and both are taken
        other = f"pvginkel-other{i}-aaaaaa"
        write_env(metadata_store, other, REPO, op=EnvOp.create)
        context.cache.set_pod(other, _ready_pod())
    write_env(
        metadata_store,
        env_id,
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, env_id, BASE - timedelta(seconds=GRACE + 300))
    fleet.published.clear()

    context.stuck_env.run_pass()

    meta = metadata_store.read(env_id)
    assert meta.op is EnvOp.start  # a bring-up op, or derive_status never reads the error at all
    assert meta.has_error
    assert meta.latest_error.severity is IssueSeverity.error
    env = context.store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.status_reason == meta.latest_error.detail
    assert fleet.errored() == {env_id}
    text = f"{meta.latest_error.title} {meta.latest_error.detail}".lower()
    assert "started the environment again" in text  # the attempt it KNOWS it made…
    assert "environment limit" in text  # …and the refusal's own words, not an invented cause
    assert "retry" not in text  # never Retry: a retry is precisely what was just tried


def test_an_exempt_env_is_brought_back_at_the_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 246 (V07 / V13): the refusal above, for a capacity-exempt env — the bring-back's start
    # is admitted though both of srvk8s4's slots are taken, so nothing is recorded.
    env_id = "pvginkel-da-exempt"
    executor = DeferredExecutor()
    context = make_context(
        config,
        settings,
        metadata_store,
        core_v1=FakeCoreV1(),
        executor=executor,
        stuck_env_clock=FakeClock(),
    )
    for i in range(2):
        other = f"pvginkel-other{i}-aaaaaa"
        write_env(metadata_store, other, REPO, op=EnvOp.create)
        context.cache.set_pod(other, _ready_pod())
    write_env(
        metadata_store,
        env_id,
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant", "capabilities": {"capacityExempt": True}},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, env_id, BASE - timedelta(seconds=GRACE + 300))

    context.stuck_env.run_pass()

    assert len(executor.pending) == 1  # the start's bring-up, submitted
    assert not metadata_store.read(env_id).has_error


def test_already_errored_env_is_skipped_no_thrash(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-04: an env flagged on a prior pass (an error entry stored) is already error →
    # skipped on every subsequent pass, with no second append and no re-emit (D2 no anti-thrash).
    service, _cache, store, fleet, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-errored",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    service.run_pass()  # first pass records the error
    error_meta = metadata_store.read("env-errored")
    assert error_meta.has_error
    first_error_time = error_meta.latest_error.time
    fleet.published.clear()

    service.run_pass()  # second pass

    again = metadata_store.read("env-errored")
    assert again.latest_error.time == first_error_time  # not re-stamped
    assert len(again.issues) == 1  # and not appended beneath — the store APPENDS, so a second
    # pass that recorded again would leave two entries with the newest carrying a later time
    assert store.get("env-errored").status == EnvStatus.error
    assert fleet.published == []  # no second frame — the projection did not move


def test_representative_mix_only_stuck_env_flagged(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-05 / TS-04-04: a mix of envs — only the genuinely stuck one gets an entry; the
    # op=delete env is dispatched to delete-resume (not left untouched, slice 062); all others
    # untouched.
    service, cache, store, fleet, _clock, env_service = _build(config, settings, metadata_store)

    # running env (op=start/create with a ready pod)
    write_env(
        metadata_store,
        "env-running",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    cache.set_pod("env-running", _ready_pod())
    # stopped env (op=stop, no pod) — derives stopped, not a bring-up op
    write_env(
        metadata_store,
        "env-stopped",
        REPO,
        op=EnvOp.stop,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    # create env WITH a pod present (still provisioning, not stuck)
    write_env(
        metadata_store,
        "env-create-pod",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    cache.set_pod("env-create-pod", LivePod(phase="Pending", ready=False))
    # start env within grace (in-flight, not stuck)
    write_env(
        metadata_store,
        "env-young",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE - 30),
    )
    # delete env (op=delete) — never stuck
    write_env(
        metadata_store,
        "env-deleting",
        REPO,
        op=EnvOp.delete,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    # the one genuinely stuck env
    write_env(
        metadata_store,
        "env-stuck",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )

    service.run_pass()

    assert store.get("env-stuck").status == EnvStatus.error
    for env_id in ("env-running", "env-stopped", "env-create-pod", "env-young", "env-deleting"):
        assert metadata_store.read(env_id).issues == [], env_id
    # exactly one env arrives at error — the stuck one
    assert fleet.errored() == {"env-stuck"}
    # the op=delete env was dispatched to delete-resume (and ONLY it — nothing recorded on it)
    assert env_service.resumed == ["env-deleting"]


def test_iterates_uncached_env_folders(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-06: an env never seen by the watch (no cache entry at all — the #60 create-before-
    # Service case) is iterated via list_env_ids() and flagged.
    service, cache, store, _emitter, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-uncached",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    # a cached, healthy env coexists so the pass is not trivially single-env
    write_env(
        metadata_store,
        "env-cached",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    cache.set_pod("env-cached", _ready_pod())

    assert cache.get_pod("env-uncached") is None  # never seen by the watch
    service.run_pass()

    assert store.get("env-uncached").status == EnvStatus.error
    assert metadata_store.read("env-cached").issues == []


# --- TS-02: loop + startup-kick wiring -------------------------------------------------


def test_loop_tick_reaches_run_pass(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01: the directly-callable _tick_once reaches run_pass and flags a stuck env.
    service, _cache, store, _emitter, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-loop",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    loop = StuckEnvLoop(service)

    loop._tick_once()

    assert store.get("env-loop").status == EnvStatus.error


def test_loop_tick_swallows_pass_exception() -> None:
    # The loop's _tick_once never propagates a pass failure (so a bad pass can't kill the loop).
    class Boom:
        def run_pass(self) -> None:
            raise RuntimeError("boom")

    loop = StuckEnvLoop(Boom())  # type: ignore[arg-type]
    loop._tick_once()  # must not raise


def test_lifespan_startup_kick_flags_stuck_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: the wired lifespan (watch.start warms the cache, then the startup stuck-env kick)
    # flags a stuck env on startup — through the wired path, not a direct call (CT-05).
    #
    # ORDERING GUARD: a healthy running env (folder past grace, op=create, BUT a live pod the
    # cluster already runs) sits alongside the stuck env. The watch resync warms that pod into
    # the cache from FakeCoreV1.list_pods(); the kick then reads it pod-bearing and leaves it
    # alone. If the kick ran BEFORE watch.start() warmed the cache, the healthy env would read
    # pod-less and be WRONGLY errored — so this assertion fails on a swapped warm/kick order.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(
        metadata_store,
        "env-startup",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    write_env(
        metadata_store,
        "env-healthy",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 10),
    )
    core = FakeCoreV1(pods=[_cluster_pod("env-healthy")])
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=FakeClock()
    )

    with parked_watch(context.watch), TestClient(create_app(context)):  # warm + stuck-env kick
        assert context.store.get("env-startup").status == EnvStatus.error
        # warmed cache → the healthy running env is NOT mass-errored by a pre-warm kick
        assert context.cache.get_pod("env-healthy") is not None
        assert metadata_store.read("env-healthy").issues == []
        assert context.store.get("env-healthy").status != EnvStatus.error
    # the loop was stopped cleanly on lifespan exit
    assert context.stuck_env_loop._stop.is_set()


def test_lifespan_startup_kick_brings_the_fleet_back_after_a_node_roll(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # #633, end to end through the WIRED lifespan: the operator's ask. srvk8s4 is drained for a
    # scheduled OS update, so the env pods AND the controller go together — nothing is awake to see
    # the pods leave, and the cluster is left with no pod of any phase for them. The replacement
    # controller's boot kick is the first thing that looks, and what it finds is each record as its
    # last op left it: a bring-up op, no error, and the pod-alive marker.
    #
    # A stopped env sits alongside and must STAY stopped. That needs no ledger of "who was really
    # running": ``set_op`` clears the marker at the source, so a stopped env carries no evidence to
    # select it with.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(
        metadata_store,
        "env-rolled",
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, "env-rolled", BASE - timedelta(seconds=GRACE + 300))
    write_env(
        metadata_store,
        "env-stopped",
        REPO,
        op=EnvOp.stop,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    core = FakeCoreV1()  # the --force eviction left no pod object behind for either env
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=FakeClock()
    )

    with parked_watch(context.watch), TestClient(create_app(context)):  # warm + stuck-env kick
        assert "env-rolled" in core.pods_named  # it is running again, with no operator action
        assert metadata_store.read("env-rolled").issues == []  # and no error on its card
        assert context.store.get("env-rolled").status != EnvStatus.error
        assert "env-stopped" not in core.pods_named  # a stopped env stays stopped…
        assert context.store.get("env-stopped").status == EnvStatus.stopped
        assert metadata_store.read("env-stopped").issues == []  # …untouched, not errored


class _ListAndWatch:
    """A ``kubernetes.watch.Watch`` stand-in that opens the way the real one does at boot: the
    stream is issued with no ``resource_version`` (``watch.py``), so the apiserver LISTS first and
    delivers a synthetic ``ADDED`` for every object that already exists, and only then streams.
    After the burst it parks on the loop's stop event, exactly as ``conftest.ParkedWatch`` does.

    ``delivered`` is released once per kind, and only once the burst has been *processed*: the
    generator is resumed only after ``on_event`` — and with it the whole composed hook — has
    returned for the object before it.

    ``release``, when given, holds the burst until the test sets it — the seam that puts the
    re-delivery at a chosen point in the lifespan instead of wherever the thread happens to land."""

    def __init__(
        self,
        stop: threading.Event,
        delivered: threading.Semaphore,
        *,
        release: threading.Event | None = None,
    ) -> None:
        self._stop = stop
        self._delivered = delivered
        self._release = release

    def stream(
        self, list_fn: Callable[..., Any], namespace: str, **kwargs: Any
    ) -> Iterator[dict[str, Any]]:
        if self._release is not None:
            assert self._release.wait(timeout=5.0), "the boot burst was never released"
        for obj in list_fn(namespace, label_selector=kwargs.get("label_selector")).items:
            yield {"type": "ADDED", "object": obj}
        self._delivered.release()
        self._stop.wait()

    def stop(self) -> None:
        return


class _BurstFirstClock(FakeClock):
    """The stuck-env pass's clock, doubling as the interleaving #735 was lost to: it does not
    answer until the watch's boot burst has been delivered through the hook for BOTH kinds, so the
    pass runs strictly AFTER the burst rather than racing it. The losing order, made deterministic
    — with the departure detector deciding off that burst, the bring-back below never happens."""

    def __init__(self, delivered: threading.Semaphore) -> None:
        super().__init__()
        self._delivered = delivered
        self.bursts = 0

    def __call__(self) -> datetime:
        while self.bursts < 2:
            assert self._delivered.acquire(timeout=5.0), "the boot burst never reached the hook"
            self.bursts += 1
        return super().__call__()


def _cluster_service(env_id: str) -> dict:
    """The env's Service as it survives a node roll — the pods go with the node, the Service does
    not — and as the boot LIST hands it back."""
    return {
        "metadata": {
            "name": f"kubecoder-{env_id}",
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
        },
        "status": {"load_balancer": {"ingress": [{"ip": "10.2.1.9"}]}},
    }


def test_the_boot_burst_does_not_beat_the_bring_back_to_the_verdict(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # #735, the whole incident through the WIRED lifespan: the 2026-08-30 roll left two of four
    # envs terminally errored, and the difference between the two that came back and the two that
    # did not was an ordering. The watch's opening list-and-watch re-delivers each surviving
    # Service as a synthetic ADDED, firing the composed hook — and the departure detector's gate 2
    # and this pass's ``_is_stuck`` are the SAME predicate (bring-up op, no error, marker), so
    # whichever landed first won: departure first latched an error, and the latch made the
    # bring-back decline for good. This test pins the losing order and requires recovery anyway.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(
        metadata_store,
        "env-rolled",
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, "env-rolled", BASE - timedelta(seconds=GRACE + 300))
    core = FakeCoreV1()  # the roll left no pod object behind…
    core.services = [_cluster_service("env-rolled")]  # …and the Service the burst re-delivers
    delivered = threading.Semaphore(0)
    clock = _BurstFirstClock(delivered)
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=clock, booting=True
    )

    with parked_watch(context.watch) as watch:
        watch._watch_factory = lambda: _ListAndWatch(watch._stop, delivered)
        with TestClient(create_app(context)):  # warm + the burst + the stuck-env kick
            assert clock.bursts == 2  # the pass really did run after the burst, not beside it
            assert "env-rolled" in core.pods_named  # it is running again, with no operator action
            assert metadata_store.read("env-rolled").issues == []  # and no error on its card
            assert context.store.get("env-rolled").status != EnvStatus.error


def test_the_lifespan_closes_the_boot_window_so_a_later_departure_records(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The suppression is a WINDOW because the lifespan closes it (app.py), and nothing else ever
    # does. A boot that skipped that call would leave the detector mute for the life of the
    # process: a departed env keeps its marker and stays error-free — ``_is_stuck``'s own predicate
    # — so this pass would silently START IT AGAIN a tick later, the shape ``_bring_back``
    # delegates to the live detector instead (D154). So: the wired lifespan as the process runs
    # it, then a real eviction the watch delivers afterwards.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(
        metadata_store,
        "env-live",
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE,
    )
    core = FakeCoreV1()
    # Healthy and this deployment's (slice 083), so the boot pass only backfills the marker on it.
    pod = seed_pod(core, "env-live", deployment_id=SAMPLE_DEPLOYMENT_ID)
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=FakeClock(), booting=True
    )

    with parked_watch(context.watch), TestClient(create_app(context)):
        assert metadata_store.read("env-live").pod_alive_at is not None  # the boot backfill

        core.delete_namespaced_pod(naming.pod_name("env-live"), context.k8s.namespace)
        context.watch.on_event("pods", {"type": "DELETED", "object": pod})

        meta = metadata_store.read("env-live")
        assert meta.has_error
        assert meta.latest_error == departure_error(meta.latest_error.time)


class _MidPassClock(FakeClock):
    """The pass's clock, doubling as the seam that lands the boot burst INSIDE the pass:
    ``run_pass`` takes ``now`` once, before it walks any env, so releasing the burst here and not
    answering until both kinds have been processed through the hook places the whole re-delivery
    after the pass has started and before it judges anything."""

    def __init__(self, release: threading.Event, delivered: threading.Semaphore) -> None:
        super().__init__()
        self._release = release
        self._delivered = delivered
        self.bursts = 0

    def __call__(self) -> datetime:
        if self.bursts == 0:
            self._release.set()
            while self.bursts < 2:
                assert self._delivered.acquire(timeout=5.0), "the boot burst never reached the hook"
                self.bursts += 1
        return super().__call__()


def test_the_lifespan_holds_the_boot_window_open_until_the_pass_returns(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The close is placed after the AWAITED pass, and that position is the fix: the pass is what
    # disarms the detector honestly (its bring-back's ``start`` clears the pod-alive marker), so a
    # close that landed any earlier would re-open #735 for every env the pass had not yet reached.
    # Here the burst is held until the pass is running and delivered before it walks a single env —
    # the interleaving a close ahead of the pass produces, made deterministic.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(
        metadata_store,
        "env-rolled",
        REPO,
        op=EnvOp.start,
        manifest={"cwd": "DesignAssistant"},
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    _stamp_marker(metadata_store, "env-rolled", BASE - timedelta(seconds=GRACE + 300))
    core = FakeCoreV1()  # no pod survived the roll…
    core.services = [_cluster_service("env-rolled")]  # …and the Service the burst re-delivers
    delivered = threading.Semaphore(0)
    release = threading.Event()
    clock = _MidPassClock(release, delivered)
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=clock, booting=True
    )

    with parked_watch(context.watch) as watch:
        watch._watch_factory = lambda: _ListAndWatch(watch._stop, delivered, release=release)
        with TestClient(create_app(context)):
            assert clock.bursts == 2  # the burst landed inside the pass, not before it
            assert "env-rolled" in core.pods_named  # brought back, so no verdict was taken off it
            assert metadata_store.read("env-rolled").issues == []
            assert context.store.get("env-rolled").status != EnvStatus.error


def test_lifespan_backfills_the_pod_alive_marker_for_an_already_running_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-08 (slice 082): the backfill, through the WIRED lifespan. An env that has been running
    # since long before the marker existed (op=start, healthy pod in the cluster, no pod event will
    # ever fire for it) is stamped by the startup stuck-env kick — which runs after watch.start()
    # warmed the cache. And the pass touches nothing else: no op change (op_set_at unchanged) and
    # no pod created.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(metadata_store, "env-running", REPO, op=EnvOp.start, op_set_at=BASE)
    before = metadata_store.read("env-running")
    assert before.pod_alive_at is None
    core = FakeCoreV1()
    # A healthy pod the cluster has been running all along, carrying THIS deployment's stamp — so
    # the boot roll (which shares this lifespan) leaves it alone and the backfill is what is under
    # test (an unstamped pod would read as stale and be rolled, clearing the very marker asserted
    # below; slice 083).
    seed_pod(core, "env-running", deployment_id=SAMPLE_DEPLOYMENT_ID)
    pods_before = dict(core.pods_named)
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=FakeClock()
    )

    with parked_watch(context.watch), TestClient(create_app(context)):  # warm + stuck-env kick
        after = metadata_store.read("env-running")
        assert after.pod_alive_at is not None  # backfilled from the observation
        assert after.op is EnvOp.start and after.op_set_at == before.op_set_at  # no op change
        assert after.issues == []
        assert core.pods_named == pods_before  # the pass creates (and deletes) no pod


def test_the_stuck_env_pass_does_not_stamp_a_pod_less_or_dead_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The backfill observes; it does not invent. A pod-less env (the stuck bring-up the pass errors)
    # and an env whose pod is a corpse both stay marker-absent — the one thing the invariant costs.
    core = FakeCoreV1()
    service, cache, _store, _emitter, _clock, _env = _build(config, settings, metadata_store, core)
    write_env(metadata_store, "env-podless", REPO, op=EnvOp.start, op_set_at=BASE)
    write_env(metadata_store, "env-corpse", REPO, op=EnvOp.start, op_set_at=BASE)
    seed_pod(core, "env-corpse", phase="Failed", ready=False)
    cache.set_pod("env-corpse", LivePod(phase="Failed", ready=False))

    service.run_pass()

    assert metadata_store.read("env-podless").pod_alive_at is None
    assert metadata_store.read("env-corpse").pod_alive_at is None


def test_the_stuck_env_backfill_does_not_stamp_from_a_stale_alive_cache_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # M1 (round 1), on the pass's own observation point: the periodic pass reads the same lossy
    # cache, which can still hold a pre-deletion snapshot of a pod the cluster already marked
    # Terminating. The confirming read is what keeps the backfill honest too.
    core = FakeCoreV1()
    service, cache, _store, _emitter, _clock, _env = _build(config, settings, metadata_store, core)
    write_env(metadata_store, "env-dying", REPO, op=EnvOp.start, op_set_at=BASE)
    seed_pod(core, "env-dying", deleting=True)  # the cluster: Terminating
    cache.set_pod("env-dying", LivePod(phase="Running", ready=True))  # the cache: stale

    service.run_pass()

    assert metadata_store.read("env-dying").pod_alive_at is None


def test_loop_stop_exits_thread_cleanly(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03: stop() sets the _stop Event so the daemon thread exits cleanly (no lingering
    # thread), mirroring the watch shutdown contract.
    service, _cache, _store, _emitter, _clock, _env = _build(config, settings, metadata_store)
    loop = StuckEnvLoop(service, tick=0.01)
    loop.start()
    loop.stop()
    loop._thread.join(timeout=2.0)
    assert loop._stop.is_set()
    assert not loop._thread.is_alive()


# --- TS-04: in-flight skip, delete-resume, orphan-folder sweep (slice 062) --------------


def _set_mtime(path: Any, when: datetime) -> None:
    ts = when.timestamp()
    os.utime(path, (ts, ts))


def test_the_pass_skips_env_with_bringup_in_flight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-01 (CT-A11): the pass + env_service share the gate (make_context). A create past grace
    # with no pod is NOT flagged error while the test holds the env's bring-up job slot (seam 3);
    # once the slot is released, a second pass DOES record the error — proving the skip was the
    # in-flight guard, additional to the 300s grace (RD-2).
    write_env(
        metadata_store,
        "env-inflight",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 60),
    )
    context = make_context(config, settings, metadata_store, stuck_env_clock=FakeClock())

    with context.env_service.gate.job("env-inflight", JobKind.bringup):
        context.stuck_env.run_pass()
        assert metadata_store.read("env-inflight").issues == []  # skipped (in flight)
        assert context.store.get("env-inflight").status != EnvStatus.error

    context.stuck_env.run_pass()  # no longer in flight → the guard no longer skips it
    assert metadata_store.read("env-inflight").has_error
    assert context.store.get("env-inflight").status == EnvStatus.error


def test_delete_resume_completes_interrupted_teardown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-02 (CT-A10): an op=delete on disk (an interrupted teardown) plus its per-env objects
    # present in the fake, no teardown in flight → run_pass resumes the teardown: the objects
    # + LB Service are deleted, the folder removed, and the departure published. Idempotent.
    env_id = "env-resume"
    write_env(metadata_store, env_id, REPO, op=EnvOp.delete, op_set_at=BASE - timedelta(seconds=10))
    core = FakeCoreV1()
    # Seed the per-env objects a real teardown must reap.
    core.pods_named[env_id] = {"metadata": {"name": env_id}}
    core.services_named[env_id] = {"metadata": {"name": env_id}}
    core.secrets[f"{env_id}-control"] = SimpleNamespace(data={})
    core.config_maps[f"{env_id}-env"] = {"metadata": {"name": f"{env_id}-env"}}
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        stuck_env_clock=FakeClock(),
    )
    assert metadata_store.env_dir(env_id).exists()

    context.stuck_env.run_pass()  # the startup-kick path resumes the teardown (InlineExecutor)

    # Name-exact reap proof: each seeded object is gone from its own store, so the teardown
    # deleted it by its real name — not merely "some object of that kind" (FakeCoreV1 records the
    # kind in `deleted` even when the named object was absent, so a kind-set check would pass on a
    # name mismatch).
    assert env_id not in core.pods_named
    assert env_id not in core.services_named  # the LB Service was released
    assert f"{env_id}-control" not in core.secrets
    assert f"{env_id}-env" not in core.config_maps
    assert not metadata_store.env_dir(env_id).exists()  # the folder was removed
    assert env_id in fleet.forgotten  # the departure reached the stream's subscribers

    context.stuck_env.run_pass()  # idempotent: no op=delete left on disk → nothing to resume


def test_orphan_folder_sweep_reaps_only_aged_metadata_less_dirs(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-11-01/02/03 (CT-A13, Q1): under the nested layout (D122) a candidate is a metadata-less
    # <slug>/envs/<hash> subtree — with an injected stuck-env clock at T, only one older than GRACE
    # (off the directory mtime, RD-3) is swept, reconstructing the env-id from the nested path; the
    # <slug>/ parent, a repos/ sibling, a fresh nested orphan, a metadata-bearing env, and system/
    # all survive, and an empty <slug>/ shell is left in place (Q1b).
    root = metadata_store.root
    root.mkdir(parents=True, exist_ok=True)
    # An AGED nested orphan <slug>/envs/<hash> (no metadata.json) → reaped (only the <hash> leaf).
    old = root / "proj-old" / "envs" / "aaaaaa"
    (old / "work").mkdir(parents=True)
    _set_mtime(old, BASE - timedelta(seconds=GRACE + 60))
    # Its project's shared repos/ clone → a project resource, NEVER touched by the sweep (Q1).
    old_repo = root / "proj-old" / "repos" / "netide-thing" / ".git"
    old_repo.mkdir(parents=True)
    # A FRESH nested orphan → survives (younger than GRACE).
    fresh = root / "proj-fresh" / "envs" / "bbbbbb"
    fresh.mkdir(parents=True)
    _set_mtime(fresh, BASE - timedelta(seconds=GRACE - 60))
    # A normal env WITH metadata.json → never an orphan candidate.
    write_env(metadata_store, "env-normal", REPO, op=EnvOp.create, op_set_at=BASE)
    # The system subdir (legitimately metadata-less) → never swept.
    system = root / "system"
    system.mkdir()
    _set_mtime(system, BASE - timedelta(seconds=GRACE + 600))

    context = make_context(config, settings, metadata_store, stuck_env_clock=FakeClock(BASE))
    context.stuck_env.run_pass()

    assert not old.exists()  # aged metadata-less nested env dir reaped (env-id proj-old-aaaaaa)
    assert (root / "proj-old").is_dir()  # the <slug>/ parent shell is LEFT in place (Q1b)
    assert old_repo.exists()  # the project's shared clone survives (never a sweep target, Q1)
    assert fresh.exists()  # fresh metadata-less subtree survives (age-gate)
    assert metadata_store.env_dir("env-normal").exists()  # metadata-bearing env survives
    assert system.exists()  # system/ is excluded from the sweep


# --- slice 103: the stuck detector's no-error gate is an ERROR gate (CT-32) --------------


def test_a_warning_only_env_is_still_judged_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `_is_stuck`'s no-error clause used to read `last_error is None`. Translated as "the list is
    # empty" it would STOP FIRING on an env whose only stored entry is a warning — a genuinely
    # stuck bring-up would then sit pod-less and unflagged forever because composition once noted
    # something it carried on past. A warning is not a recorded failure; the pass must still fire.
    service, _cache, store, fleet, _clock, _env = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-warned",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 120),
    )
    metadata_store.append_issue(
        "env-warned",
        EnvIssue(severity=IssueSeverity.warning, title="a service was dropped"),
    )

    service.run_pass()

    meta = metadata_store.read("env-warned")
    assert meta.has_error  # the pass fired and recorded its no-pod error…
    assert meta.issues[0].severity is IssueSeverity.warning  # …beneath the warning it kept
    assert store.get("env-warned").status == EnvStatus.error
    assert [(e.env_id, e.status) for e in fleet.published] == [("env-warned", EnvStatus.error)]


# --- slice 217: the pass stands down once this process has been signalled ----------------


def _actionable_fleet(metadata_store: MetadataStore, cache: LiveCache, core: FakeCoreV1) -> Any:
    """Seed one env of every shape ``run_pass`` acts on — a bring-back, a no-pod error, a marker
    backfill, an interrupted delete — plus an aged orphan folder for the sweep, and return the
    orphan's path. Every one is past the grace window, so a pass that runs at all touches all five.
    """
    write_env(
        metadata_store, "env-back", REPO, op=EnvOp.start, op_set_at=BASE - timedelta(seconds=400)
    )
    _stamp_marker(metadata_store, "env-back", BASE - timedelta(seconds=900))
    write_env(
        metadata_store, "env-stuck", REPO, op=EnvOp.start, op_set_at=BASE - timedelta(seconds=400)
    )
    write_env(metadata_store, "env-live", REPO, op=EnvOp.start, op_set_at=BASE)
    seed_pod(core, "env-live")
    cache.set_pod("env-live", _ready_pod())
    write_env(
        metadata_store, "env-gone", REPO, op=EnvOp.delete, op_set_at=BASE - timedelta(seconds=400)
    )
    orphan = metadata_store.root / "proj-orphan" / "envs" / "cccccc"
    orphan.mkdir(parents=True)
    _set_mtime(orphan, BASE - timedelta(seconds=GRACE + 60))
    return orphan


def test_a_marked_pass_does_nothing_at_all(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 217: the WHOLE pass stands down once the process has been signalled — not just the
    # bring-back. Suppressing the planned-eviction error (departure.py) removes `has_error`, until
    # then the only thing holding an outgoing controller's own pass off the env it just watched
    # depart; unguarded, its bring-back's `set_op` clears the pod-alive marker and the replacement
    # controller waits a fresh grace window and records a no-pod error instead of bringing the env
    # straight back. The backfills, the delete-resume and the orphan sweep stand down with it: they
    # cost nothing to defer to the replacement controller's boot pass.
    core = FakeCoreV1()
    mark = ShutdownMark()
    service, cache, store, fleet, _clock, env_service = _build(
        config, settings, metadata_store, core, shutdown=mark
    )
    orphan = _actionable_fleet(metadata_store, cache, core)
    mark.mark()

    service.run_pass()

    assert env_service.started == []  # no bring-back
    assert env_service.resumed == []  # no delete resumed
    assert metadata_store.read("env-stuck").issues == []  # no error recorded
    assert metadata_store.read("env-live").pod_alive_at is None  # no marker backfilled
    assert orphan.exists()  # no orphan swept
    assert fleet.errored() == set()
    assert store.get("env-stuck").status == EnvStatus.starting  # nothing derives error


def test_an_unmarked_pass_acts_on_that_same_fleet(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The control for the test above: every one of those five envs is genuinely actionable, so what
    # suppressed the pass there was the mark and not a fixture that had nothing to do.
    core = FakeCoreV1()
    service, cache, store, fleet, _clock, env_service = _build(
        config, settings, metadata_store, core
    )
    orphan = _actionable_fleet(metadata_store, cache, core)

    service.run_pass()

    assert env_service.started == ["env-back"]
    assert env_service.resumed == ["env-gone"]
    assert metadata_store.read("env-stuck").has_error
    assert metadata_store.read("env-live").pod_alive_at is not None
    assert not orphan.exists()
    assert fleet.errored() == {"env-stuck"}
    assert store.get("env-stuck").status == EnvStatus.error
