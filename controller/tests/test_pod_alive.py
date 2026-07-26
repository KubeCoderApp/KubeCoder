"""The pod-alive marker (slice 082, CT-04..CT-09).

The marker means *"under the current op, the controller observed this env's pod alive"*. These
tests drive it the way production does — seed an env folder, the live cache **and the fake
cluster**, then enter the **composed change hook** (`make_context`'s `on_change`, wired like
`context.py`) — so the stamp is proved reachable **without any bring-up running in this process**:
that is what makes it reach envs that were already running before the field existed.

Note the two-sided seeding: the cache is only the *trigger*, and the stamp confirms against the
apiserver (the cache is lossy — a stale-alive snapshot of an already-deleted pod is exactly the
false positive `test_a_stale_alive_cache_entry_does_not_stamp` pins). `seed_pod` puts the pod in
both stores of `FakeCoreV1`; a test that seeds only the cache is asserting the *absence* of a stamp.

All fake-only: no cluster, no network, no threads except the two the atomicity test races.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import LABEL_ENV_ID, LABEL_MANAGED_BY, MANAGED_BY
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod
from kubecoder_controller.metadata import EnvMetadata, EnvOp, MetadataStore, new_metadata
from kubecoder_controller.pod_alive import PodAliveObserver

from .conftest import (
    SLOW,
    CountingCoreV1,
    FakeCoreV1,
    MovingStore,
    SlowReadStore,
    _api_exception,
    make_context,
    race,
    seed_pod,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
ENV = "pvginkel-da-abc123"


class CountingStore(MetadataStore):
    """A store that counts record writes — the marker must be a *transition*, not an event: a
    steady-state running env costs zero metadata writes per hook entry (CT-09)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes = 0

    def write(self, meta: EnvMetadata) -> None:
        self.writes += 1
        super().write(meta)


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


def _observer(store: MetadataStore, cache: LiveCache, core: FakeCoreV1) -> PodAliveObserver:
    return PodAliveObserver(store, cache, K8sClient("kubecoder-prd", core, None, None))


def _live(core: FakeCoreV1, cache: LiveCache, **kwargs: Any) -> None:
    """Seed a pod that is alive in BOTH worlds — the cluster (what the stamp confirms against) and
    the cache (what triggers it)."""
    seed_pod(core, ENV, **kwargs)
    cache.set_pod(
        ENV,
        LivePod(
            phase=kwargs.get("phase", "Running"),
            ready=kwargs.get("ready", True),
            deleting=kwargs.get("deleting", False),
        ),
    )


# --- CT-04: an observed live pod stamps the marker, with no bring-up in this process ----


@pytest.mark.parametrize("op", [EnvOp.create, EnvOp.start])
@pytest.mark.parametrize(
    ("phase", "ready"),
    [("Running", True), ("Running", False), ("Pending", False), ("Pending", True)],
)
def test_observing_a_live_pod_stamps_the_marker(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    op: EnvOp,
    phase: str,
    ready: bool,
) -> None:
    # CT-04: seed the env folder, the cluster and the cache, then drive the composed hook — no
    # create/start ran in this process. Pending and Running, ready and not-ready, all count alive.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=op)
    _live(core, context.cache, phase=phase, ready=ready)

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is not None


@pytest.mark.parametrize("op", [EnvOp.stop, EnvOp.delete])
def test_a_live_pod_under_a_non_bringup_op_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, op: EnvOp
) -> None:
    # The op gate: a still-present pod under a commanded stop/delete is not evidence of a bring-up
    # having come up — the marker only ever attaches to a create/start.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=op)
    _live(core, context.cache)

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


def test_an_absent_pod_never_stamps(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)  # cache empty — no pod at all

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


# --- M1 (round 1): the cache is the TRIGGER; the apiserver is the EVIDENCE ---------------


def test_a_stale_alive_cache_entry_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The regression the confirming read exists for. The LiveCache is written only by the pods
    # watch thread, so between `delete_pod` returning and the terminating MODIFIED being delivered
    # it still holds the PRE-DELETION snapshot (deleting=False, Running). Meanwhile the bring-up's
    # own create_service replace fires a main-Service MODIFIED → the hook → observe. If the stamp
    # trusted the cache, it would record "alive" for the pod /stop just deleted, and task 03's
    # detector would then latch a durable error on a healthy /stop → /start restart.
    core = FakeCoreV1()
    context, _on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    # the cluster's truth: the old pod is Terminating…
    seed_pod(core, ENV, deleting=True)
    # …but the cache still holds the stale pre-deletion snapshot.
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True, deleting=False))

    # the hook, entered from a SERVICE event — no pod event has been delivered at all
    context.watch.on_event(
        "services",
        {
            "type": "MODIFIED",
            "object": {
                "metadata": {
                    "name": ENV,
                    "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: ENV},
                },
                "status": {"load_balancer": {"ingress": [{"ip": "10.2.1.9"}]}},
            },
        },
    )

    assert metadata_store.read(ENV).pod_alive_at is None


def test_a_cache_entry_for_a_pod_the_cluster_no_longer_has_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same lossiness, one step further on: the pod is already gone from the cluster while the
    # cache still shows it alive. The confirming read answers 404 → absent → no stamp.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))  # cluster has no such pod

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


def test_a_failed_confirming_read_never_stamps_and_never_raises(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An apiserver blip on the confirming read: never latch on an unknown, never raise into the
    # watch thread. The next hook entry retries.
    class BoomCore(FakeCoreV1):
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            raise _api_exception(500)

    core = BoomCore()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))

    on_change(ENV)  # must not raise

    assert metadata_store.read(ENV).pod_alive_at is None


# --- CT-05: a terminating pod does not stamp (the /stop → /start restart) ---------------


def test_the_terminating_old_pod_of_a_stop_start_restart_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-05: /stop then /start with the OLD pod still Terminating. set_op(start) has cleared the
    # marker (start() proceeds on a `stopping` env); the dying pod must not re-stamp it, or the
    # departure detector would latch a false error on every routine restart.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.create)
    _live(core, context.cache)
    on_change(ENV)  # the env is up: the marker is stamped
    assert metadata_store.read(ENV).pod_alive_at is not None

    # /stop: the op is recorded BEFORE the pod is touched → the marker is cleared…
    metadata_store.set_op(ENV, EnvOp.stop)
    # …and /start proceeds while the old pod is still Terminating.
    metadata_store.set_op(ENV, EnvOp.start)
    _live(core, context.cache, deleting=True)

    on_change(ENV)  # the terminating MODIFIED events of the dying pod
    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None
    # …and the NEW pod, once it is really up, does stamp it.
    _live(core, context.cache, phase="Pending", ready=False)
    on_change(ENV)
    assert metadata_store.read(ENV).pod_alive_at is not None


# --- CT-06: a failed pod does not stamp (the Retry against a corpse) --------------------


def test_a_failed_corpse_does_not_stamp_on_a_retrying_start(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-06: an env with an evicted corpse still present; the operator hits Retry → set_op(start)
    # clears the marker, and the corpse must not re-stamp it (or the failed-pod recorder would
    # re-fire during the operator's own Retry).
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache, phase="Failed", ready=False)

    on_change(ENV)
    metadata_store.set_op(ENV, EnvOp.start)  # the Retry
    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


# --- CT-07: cleared by set_op only; the stamp's op check is atomic ----------------------


def test_set_op_clears_the_marker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-07: set_op is the marker's ONE clearer — every op, including a start (a re-drive must not
    # inherit the previous pod's evidence).
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache)
    on_change(ENV)
    assert metadata_store.read(ENV).pod_alive_at is not None

    metadata_store.set_op(ENV, EnvOp.start)

    assert metadata_store.read(ENV).pod_alive_at is None


def test_other_mutators_leave_the_marker_alone(tmp_path: Path) -> None:
    # CT-07: nothing else clears it — append_issue / clear_issues / set_name all preserve it (a new
    # op invalidates the evidence).
    from kubecoder_contracts import EnvIssue, IssueSeverity

    store = MetadataStore(tmp_path)
    store.write(new_metadata(ENV, REPO))
    core, cache = FakeCoreV1(), LiveCache()
    _live(core, cache)
    _observer(store, cache, core).observe(ENV)
    stamped = store.read(ENV).pod_alive_at
    assert stamped is not None

    store.append_issue(
        ENV,
        EnvIssue(severity=IssueSeverity.error, title="boom", time=datetime.now(UTC)),
    )
    store.clear_issues(ENV)
    store.set_name(ENV, "renamed")

    assert store.read(ENV).pod_alive_at == stamped


def test_a_stamp_racing_a_set_op_never_leaves_op_start_with_the_marker_present(
    tmp_path: Path,
) -> None:
    # CT-07: the real field in test_metadata.py's `locked`-seam race (which used a stand-in), on the
    # shared SlowReadStore/race harness. With a concurrent set_op(stop) forced to interleave, the
    # record must never end up {op: start, marker: present}: either the stamp lands first and the
    # stop then clears it, or the stamp sees the new op and declines. The op is never rolled back
    # either way (the slow read widens the stamp's IN-LOCK re-read — the check the lock makes
    # atomic).
    store = SlowReadStore(tmp_path)
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    store.read_delay["slow-mutator"] = SLOW
    core, cache = FakeCoreV1(), LiveCache()
    _live(core, cache)
    observer = _observer(store, cache, core)

    race(lambda: observer.observe(ENV), lambda: store.set_op(ENV, EnvOp.stop))

    final = store.read(ENV)
    assert final.op is EnvOp.stop  # the stamp never rolls the commanded op back
    assert final.pod_alive_at is None  # and never leaves evidence under the new op


# --- M1 (round 2): evidence belongs to the op INSTANCE it was gathered under -------------


def test_a_stop_start_during_the_confirming_read_does_not_stamp_the_old_pods_evidence(
    tmp_path: Path,
) -> None:
    # The r2 regression. The dangerous interval is [record read → lock taken], and the confirming
    # read's round trip sits inside it. The full-sync restart (set_op(stop) → delete_pod →
    # set_op(start)) runs to completion during that flight and holds NO job slot — and it returns
    # the op's *value* to `start`, so a value-only check passes. The evidence, though, is about
    # the OLD pod, which no longer exists: stamping it would leave {op: start(T2), marker: present}
    # with no pod in the cluster — exactly what task 03's detector latches a durable error on, on a
    # healthy routine restart. The op-INSTANCE check (op + op_set_at) is what declines it.
    in_read, release = threading.Event(), threading.Event()

    class BlockingCore(FakeCoreV1):
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            served = super().read_namespaced_pod(name, _ns, **_kw)  # served: the pod IS alive
            in_read.set()
            release.wait(5)
            return served  # …but the response lands late, after the restart

    core, store, cache = BlockingCore(), MetadataStore(tmp_path), LiveCache()
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    seed_pod(core, ENV)  # the OLD pod, alive in the cluster
    cache.set_pod(ENV, LivePod(phase="Running", ready=True))
    observer = _observer(store, cache, core)

    watch = threading.Thread(target=lambda: observer.observe(ENV), name="watch")
    watch.start()
    assert in_read.wait(5), "the confirming read never started"

    store.set_op(ENV, EnvOp.stop)  # the full-sync restart, on the API thread…
    core.delete_namespaced_pod(ENV, "kubecoder-prd")  # …the old pod goes…
    store.set_op(ENV, EnvOp.start)  # …and op=start is re-recorded (a NEW instance)

    release.set()
    watch.join(timeout=5)
    assert not watch.is_alive()

    final = store.read(ENV)
    assert final.op is EnvOp.start  # the restart's op stands
    assert final.pod_alive_at is None  # but it carries no evidence — the old pod's is not its own
    assert core.pods_named == {} and core.pods == []  # and indeed there is no pod at all


def test_a_re_recorded_same_op_is_a_new_instance(tmp_path: Path) -> None:
    # The instance is (op, op_set_at), not op alone: a /start on an already-starting env re-records
    # the same VALUE, and that must still count as a new instance (set_op cleared the marker, so
    # evidence from before it must not be written back).
    core, store, cache = FakeCoreV1(), MetadataStore(tmp_path), LiveCache()
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    before = store.read(ENV)
    seed_pod(core, ENV)
    cache.set_pod(ENV, LivePod(phase="Running", ready=True))

    after = store.set_op(ENV, EnvOp.start)

    assert after.op is before.op  # same op value…
    assert after.op_set_at > before.op_set_at  # …different recording — a different instance
    # and a stamp taken now belongs to the NEW instance, so it lands normally
    _observer(store, cache, core).observe(ENV)
    assert store.read(ENV).pod_alive_at is not None


# --- CT-09: no repeat writes (and no repeat reads); an old record reads as marker-absent -


def test_a_steady_state_running_env_costs_no_repeat_writes_or_confirming_reads(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # CT-09: writes are transitions, not events — the hook stamps once, then never writes again for
    # a steady-state running env, however many events arrive. The confirming read is a transition
    # too: the marker gate (gate 2) short-circuits ahead of it, so a stamped env never reaches the
    # apiserver again.
    store = CountingStore(tmp_path / "zfs")
    core = CountingCoreV1()
    context, on_change = _hook(config, settings, store, core_v1=core)
    write_env(store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache)

    on_change(ENV)
    writes_after_stamp, reads_after_stamp = store.writes, core.pod_reads
    for _ in range(5):
        on_change(ENV)

    assert store.read(ENV).pod_alive_at is not None
    assert store.writes == writes_after_stamp  # not one further write
    assert core.pod_reads == reads_after_stamp  # nor one further confirming read


def test_an_env_with_no_pod_in_the_cache_never_reaches_the_apiserver(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Read economy from the other side: gate 1 (the free cache check) keeps a pod-less env — the
    # stuck bring-up, hit on every hook entry — off both the disk and the apiserver.
    core = CountingCoreV1()
    _context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)

    for _ in range(5):
        on_change(ENV)

    assert core.pod_reads == 0


# --- containment: the hook must never raise into the watch thread -----------------------


def test_the_composed_hook_contains_a_failing_stamp(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # The plan's edge requirement is about THE HOOK: a store failure inside the stamp must not raise
    # into the watch thread. Driven through the real composed on_change (not the observer alone), so
    # a future refactor that moved the containment out of `observe` fails here.
    class BoomStore(MetadataStore):
        def write(self, meta: EnvMetadata) -> None:
            if meta.pod_alive_at is not None:  # exactly the stamp write
                raise OSError("the share went away")
            super().write(meta)

    store = BoomStore(tmp_path / "zfs")
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, store, core_v1=core)
    write_env(store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache)

    on_change(ENV)  # must not raise

    assert store.read(ENV).pod_alive_at is None  # the stamp failed; the env is otherwise fine
    assert context.store.get(ENV) is not None  # and the rest of the hook still ran


def test_an_env_folder_that_raced_away_is_a_no_op(tmp_path: Path) -> None:
    # Edge: the record vanished under a delete between the cache observation and the stamp's re-read
    # → a no-op, and no folder is recreated on the share.
    store = MetadataStore(tmp_path)
    core, cache = FakeCoreV1(), LiveCache()
    _live(core, cache)

    _observer(store, cache, core).observe(ENV)

    assert store.read(ENV) is None
    assert not store.metadata_path(ENV).exists()


# --- the wiring: a real pod event through the real WatchLoop reaches the marker ---------


def test_a_pod_event_through_the_wired_watch_stamps_the_marker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The composed hook is wired into the WatchLoop (both composition roots wire it identically): a
    # plain pod MODIFIED event — the cache update AND the observation — stamps the marker.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    pod = seed_pod(core, ENV)

    context.watch.on_event("pods", {"type": "MODIFIED", "object": pod})

    assert metadata_store.read(ENV).pod_alive_at is not None


def test_a_terminating_pod_event_through_the_wired_watch_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    pod = seed_pod(core, ENV, deleting=True)

    context.watch.on_event("pods", {"type": "MODIFIED", "object": pod})

    assert metadata_store.read(ENV).pod_alive_at is None


# --- CT-35: the confirming read is a MEANINGFUL read, so it logs its outcome (task 07) --
#
# The read decides whether durable evidence (`podAliveAt`) is written, and that marker is the
# precondition for every later branch in this slice — including the loud ones. So it logs what it
# found and whether it stamped, at THIS call site: the departure detector takes the very same read
# (`pod_alive.pod_snapshot_now`) for the opposite reason — *may I latch a durable error?* — and one
# line at the shared seam would leave an operator unable to tell which branch was even running.

POD_ALIVE_LOGGER = "kubecoder_controller.pod_alive"


def _stamp_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == POD_ALIVE_LOGGER]


@pytest.mark.parametrize(
    ("shape", "found"),
    [
        ("alive", "alive"),
        ("terminating", "terminating"),
        ("failed", "failed"),
        ("absent", "absent"),
    ],
)
def test_the_confirming_read_logs_what_it_found_and_whether_it_stamped(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    shape: str,
    found: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35: all FOUR outcomes of the read leave exactly one line per stamp attempt (folded with the
    # stamp's own line — never a second one beside it). The cache is the trigger and is deliberately
    # stale-alive in every shape here; the apiserver is what decides, and the line says which.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    if shape == "alive":
        seed_pod(core, ENV)
    elif shape == "terminating":
        seed_pod(core, ENV, deleting=True)
    elif shape == "failed":
        seed_pod(core, ENV, phase="Failed", ready=False)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))  # the (lossy) trigger

    with caplog.at_level(logging.INFO, logger=POD_ALIVE_LOGGER):
        on_change(ENV)

    lines = _stamp_lines(caplog)
    assert len(lines) == 1  # ONE line per stamp attempt
    message = lines[0].getMessage()
    assert found in message  # what the read found
    stamped = metadata_store.read(ENV).pod_alive_at is not None
    assert stamped is (shape == "alive")
    assert ("marker set" in message) is stamped  # …and whether it stamped


def test_a_restart_landing_under_the_confirming_read_logs_the_declined_stamp(
    config: ControllerConfig,
    settings: Settings,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35 / CT-35b: the decline the read itself cannot see — the op instance moved under it (a
    # /stop → /start racing the read; the threading test above proves it happens, this pins what it
    # SAYS). It is the signature an operator staring at a marker-less running env is looking for,
    # and it was completely silent. This sentence is for THIS cause only: the record really did move
    # and the marker really is clear — which is what makes the concurrent-stamp decline below (same
    # branch, benign, marker set) a different line rather than a reworded one.
    store = MovingStore(tmp_path / "zfs")
    core = FakeCoreV1()
    context, _on_change = _hook(config, settings, store, core_v1=core)
    write_env(store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache)
    store.arm(EnvOp.start)  # the restart lands while the confirming read is in flight

    with caplog.at_level(logging.INFO, logger=POD_ALIVE_LOGGER):
        context.pod_alive.observe(ENV)

    assert store.read(ENV).pod_alive_at is None  # declined: the evidence is about the OLD pod
    lines = _stamp_lines(caplog)
    assert len(lines) == 1
    assert "moved under the read" in lines[0].getMessage()
    assert "marker set" not in lines[0].getMessage()  # it did not stamp, and does not say it did


def test_a_concurrent_observation_that_stamped_first_declines_with_its_own_line(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35a: the SECOND cause of the same decline, and it is not a race the record lost — nothing
    # moved. Both of `observe()`'s production callers are live at controller start (the watch hook
    # fires as the cache warms; the recovery pass backfills every already-running env — CT-08), so
    # two observations of one unstamped, alive env routinely clear gate 2 together, both take the
    # confirming read, and the loser's in-lock re-check finds the winner's stamp — under the SAME op
    # instance. The marker IS set, the evidence is the same evidence, and the decline costs nothing.
    # Reporting it as "marker not set — the record moved under the read" (while printing
    # marker=<timestamp> in its own args) sends the operator who greps this line after a restart —
    # the exact operator it was written for — hunting a /stop → /start that never happened.
    in_read, release = threading.Event(), threading.Event()

    class BlockingCore(FakeCoreV1):
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            served = super().read_namespaced_pod(name, _ns, **_kw)  # served: the pod IS alive
            if threading.current_thread().name == "watch":  # only the loser's read is held open
                in_read.set()
                release.wait(5)
            return served

    core, store, cache = BlockingCore(), MetadataStore(tmp_path), LiveCache()
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    _live(core, cache)
    observer = _observer(store, cache, core)
    instance = store.read(ENV).op_instance

    with caplog.at_level(logging.INFO, logger=POD_ALIVE_LOGGER):
        watch = threading.Thread(target=lambda: observer.observe(ENV), name="watch")
        watch.start()
        assert in_read.wait(5), "the confirming read never started"

        observer.observe(ENV)  # the recovery backfill — same env, same instance: it stamps first

        release.set()
        watch.join(timeout=5)
        assert not watch.is_alive()

    meta = store.read(ENV)
    assert meta.pod_alive_at is not None  # the marker IS set: the decline is benign
    assert meta.op_instance == instance  # …and the record never moved under anyone

    declines = [r for r in _stamp_lines(caplog) if "marker set" not in r.getMessage()]
    assert len(declines) == 1  # the winner's stamp line, plus this one — and no more
    message = declines[0].getMessage()
    assert "marker not set" not in message  # the marker is set; the line may not deny its own args
    assert "moved under the read" not in message  # and no /stop → /start is blamed for it
    assert meta.pod_alive_at in declines[0].args  # it names the stamp it found, in lazy args


def test_a_stamped_env_says_nothing_further(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The steady state stays QUIET: an already-stamped env stops at gate 2, ahead of the read — so
    # the marker's line is a transition, not a per-event drumbeat on the watch thread.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    _live(core, context.cache)

    with caplog.at_level(logging.INFO, logger=POD_ALIVE_LOGGER):
        on_change(ENV)
        assert len(_stamp_lines(caplog)) == 1  # the stamp
        caplog.clear()
        for _ in range(5):
            on_change(ENV)

    assert _stamp_lines(caplog) == []
