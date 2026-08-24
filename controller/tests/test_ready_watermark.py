"""The last-Ready restart watermark (slice 184).

The watermark means *"on the pod it names, this is where each container's restart counters stood
the last time the controller observed that pod Ready"*. It is a durable INPUT to a live verdict —
the crash-loop delta of a pod that has served — and never the verdict itself.

These tests drive it the way production does — seed an env folder, the live cache **and the fake
cluster**, then enter the **composed change hook** (``make_context``'s ``on_change``, wired like
``context.py``) — so the stamp is proved reachable without any bring-up running in this process.

Note the two-sided seeding: the cache is only the *trigger*, and the stamp confirms against the
apiserver, because between a ``delete_pod`` returning and that pod's terminating event landing the
cache still holds the outgoing pod's snapshot. A test that seeds only the cache is asserting the
*absence* of a stamp; a test that seeds the two differently is asserting which of them is recorded.

All fake-only: no cluster, no network, no threads except the one atomicity test's two.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, live_pod_from_obj
from kubecoder_controller.metadata import (
    EnvMetadata,
    EnvOp,
    MetadataStore,
    ReadyWatermark,
    new_metadata,
)
from kubecoder_controller.ready_watermark import ReadyWatermarkObserver

from .conftest import (
    SLOW,
    CountingCoreV1,
    DeferredExecutor,
    FakeCoreV1,
    MovingStore,
    SlowReadStore,
    make_context,
    race,
    seed_pod,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
ENV = "pvginkel-da-abc123"
WATERMARK_LOGGER = "kubecoder_controller.ready_watermark"


class CountingStore(MetadataStore):
    """A store that counts record writes — the watermark must be a *transition*, not an event: a
    steady-state Ready env costs zero metadata writes per hook entry."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes = 0

    def write(self, meta: EnvMetadata) -> None:
        self.writes += 1
        super().write(meta)


def _containers(**counts: int) -> list[dict[str, Any]]:
    """Container statuses in the shape the status subresource carries them — a name and that
    container's own restart count, which is all the position reads."""
    return [{"name": name, "restart_count": count} for name, count in counts.items()]


def _restarts(store: MetadataStore, env_id: str) -> dict[str, int] | None:
    """The recorded position — what P3 subtracts from — off the watermark that carries it."""
    watermark = store.read(env_id).restarts_at_last_ready
    return None if watermark is None else watermark.restarts


def _hook(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    **kwargs: Any,
) -> tuple[Any, Any]:
    """The wired composition root: returns (context, on_change) — the hook the watch calls, with the
    observation composed ahead of the reconciler exactly as production wires it."""
    context = make_context(config, settings, metadata_store, **kwargs)
    return context, context.watch._on_change


def _observer(store: MetadataStore, cache: LiveCache, core: FakeCoreV1) -> ReadyWatermarkObserver:
    return ReadyWatermarkObserver(store, cache, K8sClient("kubecoder-prd", core, None))


def _seed_both(
    core: FakeCoreV1,
    cache: LiveCache,
    *,
    containers: list[dict[str, Any]] | None = None,
    init_containers: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Seed one pod into BOTH worlds — the cluster (what the stamp confirms against) and the cache
    (what triggers it) — so the two agree. The cache entry is the extraction of the seeded object,
    so it cannot drift from what the confirming read will find."""
    obj = seed_pod(
        core, ENV, container_statuses=containers, init_container_statuses=init_containers, **kwargs
    )
    cache.set_pod(ENV, live_pod_from_obj(obj))
    return obj


# --- the stamp: a Ready pod records where its containers stand --------------------------


@pytest.mark.parametrize("op", [EnvOp.create, EnvOp.start])
def test_observing_a_ready_pod_records_where_its_containers_stand(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, op: EnvOp
) -> None:
    # Seed the env folder, the cluster and the cache, then drive the composed hook — no create/start
    # ran in this process, which is what makes the watermark reach an env that was already running
    # before the field existed. The position is per container and the native sidecar is in it.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=op)
    _seed_both(
        core,
        context.cache,
        containers=_containers(dev=1),
        init_containers=_containers(postgres=4),
    )

    on_change(ENV)

    assert _restarts(metadata_store, ENV) == {"dev": 1, "postgres": 4}


@pytest.mark.parametrize(("phase", "ready"), [("Running", False), ("Pending", False)])
def test_a_pod_that_is_not_ready_records_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    phase: str,
    ready: bool,
) -> None:
    # The watermark is where the counting starts, so only a Ready pod may move it. A pod that is up
    # but has not got there — the bring-up, and the crash loop — leaves it exactly as it was.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, phase=phase, ready=ready, containers=_containers(dev=3))

    on_change(ENV)

    assert metadata_store.read(ENV).restarts_at_last_ready is None


def test_a_pod_that_stops_being_ready_leaves_the_watermark_where_it_was(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE behaviour the whole field exists for: an env that served, then started crashing. The
    # watermark stays at the position of the last Ready however many events the loop produces, so
    # the distance between it and the live counters is the restarts taken with no Ready in between.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, containers=_containers(dev=0))
    on_change(ENV)

    for restarts in (1, 2, 3):
        _seed_both(core, context.cache, ready=False, containers=_containers(dev=restarts))
        on_change(ENV)

    assert _restarts(metadata_store, ENV) == {"dev": 0}


@pytest.mark.parametrize("op", [EnvOp.stop, EnvOp.delete])
def test_a_ready_pod_under_a_non_bringup_op_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, op: EnvOp
) -> None:
    # The op gate, shared with the pod-alive marker (``BRINGUP_OPS``): a still-Ready pod under a
    # commanded stop/delete belongs to a pod on its way out, and its counters are about to be void.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=op)
    _seed_both(core, context.cache, containers=_containers(dev=2))

    on_change(ENV)

    assert metadata_store.read(ENV).restarts_at_last_ready is None


def test_a_terminating_ready_pod_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A pod is Ready right up to the moment it is torn down. Its counters die with it — the
    # replacement starts at zero — so a Terminating pod is never a position worth recording.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, deleting=True, containers=_containers(dev=2))

    on_change(ENV)

    assert metadata_store.read(ENV).restarts_at_last_ready is None


# --- the confirming read: the cache is the trigger, the cluster is the evidence ----------


def test_a_stale_ready_cache_entry_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The window this closes: `delete_pod` has returned but the terminating MODIFIED has not landed,
    # so the cache still shows the outgoing pod Ready — and the hook fires from any pod OR service
    # event, so a /start's own `create_service` replace fires one right there. Recording the old
    # pod's position under the new start is what would take the delta negative and silence this env
    # for good, so the stamp asks the apiserver first.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(
        ENV, LivePod(phase="Running", ready=True, container_restarts=frozenset({("dev", 7)}))
    )  # the cache only — the cluster has no such pod

    on_change(ENV)

    assert metadata_store.read(ENV).restarts_at_last_ready is None


def test_the_recorded_position_is_the_confirmed_pods_not_the_caches(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stamp does not merely *gate* on the confirming read, it records what that read returned:
    # a cache lagging the cluster by a restart must not freeze the watermark one behind.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    seed_pod(core, ENV, container_statuses=_containers(dev=2))
    context.cache.set_pod(
        ENV, LivePod(phase="Running", ready=True, container_restarts=frozenset({("dev", 1)}))
    )

    on_change(ENV)

    assert _restarts(metadata_store, ENV) == {"dev": 2}


def test_a_ready_pod_event_through_the_wired_watch_records_the_position(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The composed hook is wired into the WatchLoop (both composition roots wire it identically): a
    # plain pod MODIFIED event — the cache update AND the observation — stamps the watermark.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    pod = seed_pod(core, ENV, container_statuses=_containers(dev=5))

    context.watch.on_event("pods", {"type": "MODIFIED", "object": pod})

    assert _restarts(metadata_store, ENV) == {"dev": 5}


# --- not a one-shot: recovery re-stamps -------------------------------------------------


def test_a_pod_that_comes_back_ready_re_stamps_the_watermark(tmp_path: Path) -> None:
    # Where this parts company with the pod-alive marker, which is written once per op and never
    # again. A pod that goes Ready, loops, and comes back Ready moves the watermark up to its new
    # position — which is what takes the crash-loop delta back to zero on a recovery, so nothing
    # sticky survives one.
    store, core, cache = MetadataStore(tmp_path), FakeCoreV1(), LiveCache()
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    observer = _observer(store, cache, core)

    _seed_both(core, cache, containers=_containers(dev=0))
    observer.observe(ENV)
    assert _restarts(store, ENV) == {"dev": 0}

    _seed_both(core, cache, ready=False, containers=_containers(dev=2))
    observer.observe(ENV)
    _seed_both(core, cache, containers=_containers(dev=2))
    observer.observe(ENV)

    assert _restarts(store, ENV) == {"dev": 2}


# --- the pod it was taken from: what invalidates the watermark, and what does not --------


def test_the_watermark_names_the_pod_its_position_came_from(tmp_path: Path) -> None:
    # The one guard against measuring one pod's history against another's: k8s starts a replacement
    # pod's counters at zero, so a position read against the wrong pod goes NEGATIVE — which reads
    # as "not looping" and silences that env. The record says which pod it is about, and a reader
    # holding any other pod reads it as absent.
    store, core, cache = MetadataStore(tmp_path), FakeCoreV1(), LiveCache()
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    observer = _observer(store, cache, core)

    _seed_both(core, cache, uid="pod-a", containers=_containers(dev=5))
    observer.observe(ENV)
    assert store.read(ENV).restarts_at_last_ready == ReadyWatermark(
        pod_uid="pod-a", restarts={"dev": 5}
    )

    # The pod is replaced: the successor is a different object, counting from zero, and it has not
    # got to Ready yet — so nothing re-stamps.
    _seed_both(core, cache, uid="pod-b", ready=False, containers=_containers(dev=0))
    observer.observe(ENV)
    assert store.read(ENV).restarts_at_last_ready.pod_uid == "pod-a"
    assert cache.get_pod(ENV).uid == "pod-b"  # …which is not the pod on the record

    # And when the successor serves, the record becomes about it.
    _seed_both(core, cache, uid="pod-b", containers=_containers(dev=0))
    observer.observe(ENV)
    assert store.read(ENV).restarts_at_last_ready == ReadyWatermark(
        pod_uid="pod-b", restarts={"dev": 0}
    )


def test_a_retry_on_the_still_looping_pod_keeps_the_watermark(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An op change is not a pod change. `/start` is the Retry the bot puts in front of an operator
    # whose env has just been diagnosed, and a Retry against a live pod is a create no-op that
    # leaves that pod — and its counters — exactly where they are (k8s.create_pod, D7). A clearer
    # on the op would drop the baseline of the pod that goes on looping, and a pod that never reads
    # Ready again can never restore it: the env this field exists for would go back to reading as
    # an unexplained bring-up for the whole interval the diagnosis is owed for.
    core = FakeCoreV1()
    context, on_change = _hook(
        config, settings, metadata_store, core_v1=core, executor=DeferredExecutor()
    )
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, containers=_containers(dev=0))
    on_change(ENV)
    assert _restarts(metadata_store, ENV) == {"dev": 0}

    _seed_both(core, context.cache, ready=False, containers=_containers(dev=4))
    on_change(ENV)

    context.env_service.start(ENV)  # the operator's Retry (the synchronous half)
    on_change(ENV)

    assert _restarts(metadata_store, ENV) == {"dev": 0}


def test_no_mutator_takes_the_watermark_away(tmp_path: Path) -> None:
    # The record's own mutators describe the env, not its pod: a new op, an appended issue, a
    # rename or a cleared issues list all leave the same pod running where it was. Only a Ready
    # observation moves the watermark, and only a different pod invalidates it.
    from kubecoder_contracts import EnvIssue, IssueSeverity

    store, core, cache = MetadataStore(tmp_path), FakeCoreV1(), LiveCache()
    store.write(new_metadata(ENV, REPO))
    _seed_both(core, cache, containers=_containers(dev=1))
    _observer(store, cache, core).observe(ENV)
    stamped = store.read(ENV).restarts_at_last_ready
    assert stamped.restarts == {"dev": 1}

    store.append_issue(
        ENV, EnvIssue(severity=IssueSeverity.error, title="boom", time=datetime.now(UTC))
    )
    store.clear_issues(ENV)
    store.set_name(ENV, "renamed")
    assert store.set_op(ENV, EnvOp.start).restarts_at_last_ready == stamped

    assert store.read(ENV).restarts_at_last_ready == stamped


def test_a_record_written_before_the_field_existed_reads_as_absent(tmp_path: Path) -> None:
    # Absence is not evidence: an env whose record predates the field — like one that has simply
    # never been observed Ready — carries no position, and everything downstream must read it
    # exactly as it did before. ``extra="ignore"`` plus the default is what makes that load.
    store = MetadataStore(tmp_path)
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    path = store.metadata_path(ENV)
    raw = path.read_text(encoding="utf-8")
    assert "restartsAtLastReady" in raw  # the writer emits it…
    path.write_text(raw.replace('"restartsAtLastReady":null,', ""), encoding="utf-8")

    assert store.read(ENV).restarts_at_last_ready is None  # …and its absence loads clean


# --- the op instance: evidence never lands under the pod it is not about ----------------


def test_a_set_op_landing_under_the_confirming_read_declines_the_stamp(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The record is mutable for the whole flight: the restart (set_op(stop) → delete_pod →
    # set_op(start)) holds no job slot, so it can run to completion inside the confirming read's
    # round trip. Checking only that the op is *still* a bring-up would let evidence about the
    # outgoing pod land on the record the incoming pod's own stamp belongs to. The evidence is
    # bound to the op INSTANCE instead.
    store = MovingStore(tmp_path)
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    core, cache = FakeCoreV1(), LiveCache()
    _seed_both(core, cache, containers=_containers(dev=6))
    store.arm(EnvOp.start)  # a /stop → /start completes under the read; the op VALUE is unchanged

    with caplog.at_level(logging.INFO, logger=WATERMARK_LOGGER):
        _observer(store, cache, core).observe(ENV)

    assert store.read(ENV).restarts_at_last_ready is None  # the evidence is about the OLD pod
    assert any("moved under the read" in r.message for r in caplog.records)


def test_a_stamp_racing_a_set_op_never_leaves_a_bringup_carrying_the_old_position(
    tmp_path: Path,
) -> None:
    # The same guard under real concurrency, on the shared SlowReadStore/race harness: a
    # concurrent set_op(stop) forced to interleave moves the instance under the stamp, which then
    # declines rather than writing evidence the new op never observed. Nothing else would catch it
    # — an op change clears no watermark; only a Ready observation moves one.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    store.read_delay["slow-mutator"] = SLOW
    core, cache = FakeCoreV1(), LiveCache()
    _seed_both(core, cache, containers=_containers(dev=2))
    observer = _observer(store, cache, core)

    race(lambda: observer.observe(ENV), lambda: store.set_op(ENV, EnvOp.stop))

    final = store.read(ENV)
    assert final.op is EnvOp.stop
    assert final.restarts_at_last_ready is None


# --- economy: writes AND confirming reads are transitions -------------------------------


def test_a_steady_state_ready_env_costs_no_repeat_writes_or_confirming_reads(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # The hook stamps once, then never writes again for an env sitting Ready at the same position,
    # however many events arrive. The confirming read is a transition too: the record gate
    # short-circuits ahead of it, so a stamped env never reaches the apiserver again.
    store = CountingStore(tmp_path / "zfs")
    core = CountingCoreV1()
    context, on_change = _hook(config, settings, store, core_v1=core)
    write_env(store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, containers=_containers(dev=1))

    on_change(ENV)
    writes_after_stamp, reads_after_stamp = store.writes, core.pod_reads
    for _ in range(5):
        on_change(ENV)

    assert _restarts(store, ENV) == {"dev": 1}
    assert store.writes == writes_after_stamp  # not one further write
    assert core.pod_reads == reads_after_stamp  # nor one further confirming read


def test_a_pod_less_env_reaches_neither_the_disk_nor_the_apiserver(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Economy from the other side: the free cache check keeps a pod-less env — and a crash-looping
    # one, which is the env firing the most events — off the apiserver entirely.
    core = CountingCoreV1()
    _context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)

    for _ in range(5):
        on_change(ENV)

    assert core.pod_reads == 0


# --- the backfill, and containment ------------------------------------------------------


def test_the_stuck_env_pass_backfills_an_env_that_has_been_ready_all_along(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The second observation point, and the only one an env that was already running before the
    # field existed ever reaches: such a pod fires no watch events of its own, so nothing but the
    # pass would ever look at it. The pass runs after the watch has warmed the cache.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, containers=_containers(dev=9))

    context.stuck_env.run_pass()

    assert _restarts(metadata_store, ENV) == {"dev": 9}


def test_the_composed_hook_contains_a_failing_stamp(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # A store failure inside the stamp must not raise into the watch thread. Driven through the real
    # composed on_change (not the observer alone), so a refactor that moved the containment out of
    # ``observe`` fails here.
    class BoomStore(MetadataStore):
        def write(self, meta: EnvMetadata) -> None:
            if meta.restarts_at_last_ready is not None:  # exactly the stamp write
                raise OSError("the share went away")
            super().write(meta)

    store = BoomStore(tmp_path / "zfs")
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, store, core_v1=core)
    write_env(store, ENV, REPO, op=EnvOp.start)
    _seed_both(core, context.cache, containers=_containers(dev=1))

    on_change(ENV)  # must not raise

    assert store.read(ENV).restarts_at_last_ready is None  # the stamp failed…
    assert context.store.get(ENV) is not None  # …and the rest of the hook still ran


def test_an_env_folder_that_raced_away_is_a_no_op(tmp_path: Path) -> None:
    # Edge: the record vanished under a delete between the cache observation and the stamp's
    # re-read → a no-op, and no folder is recreated on the share.
    store, core, cache = MetadataStore(tmp_path), FakeCoreV1(), LiveCache()
    _seed_both(core, cache, containers=_containers(dev=1))

    _observer(store, cache, core).observe(ENV)

    assert store.read(ENV) is None
    assert not store.metadata_path(ENV).exists()

