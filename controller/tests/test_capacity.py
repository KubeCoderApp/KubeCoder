from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes.client.rest import ApiException

from kubecoder_contracts import Environment
from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.config import (
    ControllerConfig,
    NodeConfig,
    PlacementConfig,
    Settings,
)
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.quantity import parse_quantity
from kubecoder_controller.store import EnvironmentStore

from .conftest import (
    SAMPLE_MANIFEST,
    FakeCoreV1,
    FakeMetricsV1,
    _api_exception,
    make_store,
    seed_pod,
    write_corrupt_env,
    write_env,
)

# A manifest asking the node's count to leave the env out (slice 246).
EXEMPT_MANIFEST: dict[str, Any] = {
    **SAMPLE_MANIFEST,
    "capabilities": {**SAMPLE_MANIFEST["capabilities"], "capacityExempt": True},
}


def _admitting(service: CapacityService, env_id: str) -> Environment:
    """``env_id``'s projection — what ``/start``, ``/restart`` and ``/reset`` hand the gate."""
    env = service._store.get(env_id)
    assert env is not None
    return env


def _service(config, settings, metadata_store, *, running: int) -> CapacityService:
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    for i in range(running):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    # a stopped env with no pod never counts against the gate
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    # default node srvk8s4 + placement labels
    k8s = K8sClient(settings.namespace, FakeCoreV1(), FakeMetricsV1())
    return CapacityService(config, settings, store, k8s)


def test_target_node_from_placement_labels(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # SAMPLE_CONFIG nodes: {srvk8s4: maxEnvironments 2}; the fake node carries the labels
    service = _service(config, settings, metadata_store, running=0)
    assert service.target_node() == "srvk8s4"


def test_admission_allows_under_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(config, settings, metadata_store, running=1)  # cap is 2
    service.check_admission()  # 1 running < 2 → ok


def test_admission_blocks_at_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(config, settings, metadata_store, running=2)  # at the cap of 2
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    problem = exc.value.problem
    assert problem.status == 409
    assert problem.type == "admission-blocked"
    extra = problem.model_dump(by_alias=True)
    assert extra["node"] == "srvk8s4"
    assert extra["runningEnvironments"] == 2
    assert extra["maxEnvironments"] == 2


def test_admission_excludes_own_slot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 2 running (at cap) but starting one of them excludes its own slot → admitted
    service = _service(config, settings, metadata_store, running=2)
    service.check_admission(env=_admitting(service, "e-run0"))


def _with_overflow(config: ControllerConfig, slots: int) -> ControllerConfig:
    return config.model_copy(
        update={"timers": config.timers.model_copy(update={"overflow_slots": slots})}
    )


@pytest.mark.parametrize(("running", "overflowing"), [(1, False), (2, True), (3, True)])
def test_the_overflow_allowance_admits_up_to_the_cap_plus_the_overflow_slots(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    running: int,
    overflowing: bool,
) -> None:
    # Slice 240 (V02 / V03): cap 2 plus 2 overflow slots. Below the cap the admission is an
    # ordinary one; at or above it, an overflow start.
    service = _service(_with_overflow(config, 2), settings, metadata_store, running=running)
    assert service.check_admission(overflow=True) is overflowing


def test_the_overflow_allowance_refuses_once_the_overflow_slots_are_taken(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(_with_overflow(config, 2), settings, metadata_store, running=4)
    with pytest.raises(ProblemException) as exc:
        service.check_admission(overflow=True)
    extra = exc.value.problem.model_dump(by_alias=True)
    assert (extra["runningEnvironments"], extra["maxEnvironments"]) == (4, 2)


def test_overflow_slots_never_admit_a_start_without_the_allowance(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(_with_overflow(config, 2), settings, metadata_store, running=2)
    with pytest.raises(ProblemException):
        service.check_admission()


def _add_leased(
    metadata_store: MetadataStore, cache: LiveCache, env_id: str, *, node: str = "srvk8s4"
) -> None:
    write_env(metadata_store, env_id, "pvginkel/C", manifest=SAMPLE_MANIFEST)
    cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name=node, overflow_lease="t-nightly")
    )


@pytest.mark.parametrize(("exclude", "running"), [(None, 3), ("e-run0", 2)])
def test_the_at_cap_refusal_reports_the_overflow_in_use_and_the_budget(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    exclude: str | None,
    running: int,
) -> None:
    # Slice 240 (V16): beside the slot count and the node's own cap, the overflow in use — the
    # slot-occupying envs on the node whose pod carries the lease — and the overflow budget. A
    # leased pod on another node is not this node's overflow.
    service, _store, cache = _gate_service(_with_overflow(config, 2), settings, metadata_store)
    for i in range(2):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    _add_leased(metadata_store, cache, "e-leased")
    _add_leased(metadata_store, cache, "e-leased-elsewhere", node="srvk8s9")

    with pytest.raises(ProblemException) as exc:
        service.check_admission(env=None if exclude is None else _admitting(service, exclude))

    extra = exc.value.problem.model_dump(by_alias=True)
    assert (
        extra["runningEnvironments"],
        extra["maxEnvironments"],
        extra["overflowEnvironments"],
        extra["overflowSlots"],
    ) == (running, 2, 1, 2)


def test_the_overflow_allowance_still_refuses_an_uncapped_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D140 stands with the allowance: no cap, nothing to overflow.
    config = _with_overflow(config, 2).model_copy(update={"nodes": {}})
    service = _service(config, settings, metadata_store, running=0)
    with pytest.raises(ProblemException) as exc:
        service.check_admission(overflow=True)
    assert "runningEnvironments" not in exc.value.problem.model_dump(by_alias=True)


def test_admission_refuses_an_uncapped_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D140 — the gate fails closed: no `maxEnvironments` entry for the resolved node is a
    # misconfiguration, not a licence to admit. It refuses even with nothing running, and the
    # problem names the node and points at the entry to add; it carries NO cap numbers, so the
    # bot's "at capacity (n/m)" line degrades to title + detail (render.py's three-key guard).
    config = config.model_copy(update={"nodes": {}})  # no cap for the node
    service = _service(config, settings, metadata_store, running=0)
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    problem = exc.value.problem
    assert problem.status == 409
    assert problem.type == "admission-blocked"
    assert "srvk8s4" in problem.title
    assert problem.detail is not None
    assert "maxEnvironments" in problem.detail
    extra = problem.model_dump(by_alias=True)
    assert extra["node"] == "srvk8s4"
    assert "runningEnvironments" not in extra
    assert "maxEnvironments" not in extra


def test_admission_refuses_an_uncapped_node_even_when_excluding_own_slot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # /start and /reset pass their own env id; the uncapped refusal is about the config, not the
    # count, so the exclusion cannot buy a way past it.
    config = config.model_copy(update={"nodes": {}})
    service = _service(config, settings, metadata_store, running=1)
    with pytest.raises(ProblemException) as exc:
        service.check_admission(env=_admitting(service, "e-run0"))
    assert exc.value.problem.status == 409


def _gate_service(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[CapacityService, EnvironmentStore, LiveCache]:
    """The gate over an empty fixture, with the cache and the projection the test seeds through —
    the union rule is read off ``Environment.pod``, so a test has to be able to give an env a pod
    the status does not imply."""
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    k8s = K8sClient(settings.namespace, FakeCoreV1(), FakeMetricsV1())
    return CapacityService(config, settings, store, k8s), store, cache


@pytest.mark.parametrize(
    ("op", "phase", "ready", "deleting", "expected_status"),
    [
        (EnvOp.create, "Failed", False, False, "error"),  # #410's own case: an evicted corpse
        (EnvOp.stop, "Running", True, False, "stopping"),  # a pod still being torn down
        (EnvOp.stop, "Running", True, True, "stopping"),  # …and one already Terminating
    ],
)
def test_an_env_holding_a_pod_keeps_its_slot_whatever_its_status(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    op: EnvOp,
    phase: str,
    ready: bool,
    deleting: bool,
    expected_status: str,
) -> None:
    # R2/#410: a pod's lifecycle is independent of the derived status, so an env whose status counts
    # zero can still be holding memory on the taint-dedicated node. Admitting against the slot it
    # released would overcommit the node the cap exists to protect, so the gate counts any env with
    # a pod object — Running, Pending, Terminating or a Failed corpse alike (D140's fail-closed
    # posture).
    service, store, cache = _gate_service(config, settings, metadata_store)
    write_env(metadata_store, "e-run", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    cache.set_pod("e-run", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    write_env(metadata_store, "e-idle", "pvginkel/B", op=op, manifest=SAMPLE_MANIFEST)
    cache.set_pod(
        "e-idle",
        LivePod(phase=phase, ready=ready, deleting=deleting, node_name="srvk8s4"),
    )
    idle = store.get("e-idle")
    assert idle.status.value == expected_status
    assert not idle.status.counts_against_admission  # the status releases the slot…

    with pytest.raises(ProblemException) as exc:  # …and the pod holds it anyway (cap is 2)
        service.check_admission()
    extra = exc.value.problem.model_dump(by_alias=True)
    assert extra["runningEnvironments"] == 2


def test_a_pod_less_env_whose_status_counts_still_holds_its_slot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The union's other term, and why the pod is not the whole predicate: two concurrent
    # `POST /environments` must still serialise. Neither has a pod yet, so a pod-only gate would
    # admit both against the same free slot — fail-open in the opposite direction from #410.
    service, _store, _cache = _gate_service(config, settings, metadata_store)
    for env_id in ("e-new1", "e-new2"):  # provisioning, no pod on either
        write_env(metadata_store, env_id, "pvginkel/A", manifest=SAMPLE_MANIFEST)
    with pytest.raises(ProblemException) as exc:  # cap is 2
        service.check_admission()
    assert exc.value.problem.model_dump(by_alias=True)["runningEnvironments"] == 2


def test_a_pod_on_another_node_does_not_count_against_the_target_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Node attribution is unchanged by the union: an env with a pod is attributed by that pod's
    # nodeName, so a slot-holding pod parked on another node is not this node's problem.
    service, _store, cache = _gate_service(config, settings, metadata_store)
    for env_id in ("e-elsewhere1", "e-elsewhere2"):
        write_env(metadata_store, env_id, "pvginkel/A", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
        cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s9"))
    service.check_admission()  # nothing on srvk8s4 → admitted


# --- slice 246: an exempt env holds no slot ----------------------------------------------


def _exempt_on_a_full_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[CapacityService, EnvironmentStore, LiveCache]:
    """srvk8s4 at its cap of 2 with counted envs, beside two stopped envs: ``e-exempt``, and
    ``e-stop``, which is not."""
    service, store, cache = _gate_service(config, settings, metadata_store)
    for i in range(2):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    write_env(metadata_store, "e-exempt", "pvginkel/X", op=EnvOp.stop, manifest=EXEMPT_MANIFEST)
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    return service, store, cache


def test_an_exempt_env_is_admitted_at_a_full_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07 / V10: the count is at the cap, and the exempt env's start, restart or reset — every
    # one of them hands the gate the env it admits — is admitted on it all the same.
    service, store, _cache = _exempt_on_a_full_node(config, settings, metadata_store)
    with pytest.raises(ProblemException):
        service.check_admission(env=store.get("e-stop"))
    assert service.check_admission(env=store.get("e-exempt")) is False


def test_an_exempt_start_is_never_an_overflow_start(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V15: with the timer allowance and the count at the cap, an ordinary env's start would take an
    # overflow slot; the exempt env's takes none, so the gate answers "not an overflow start".
    service, store, _cache = _exempt_on_a_full_node(
        _with_overflow(config, 1), settings, metadata_store
    )
    assert service.check_admission(env=store.get("e-stop"), overflow=True) is True
    assert service.check_admission(env=store.get("e-exempt"), overflow=True) is False


def test_running_exempt_envs_hold_no_slot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07 / V10 / V13: an exempt env is out of the count whatever its status or pod — running,
    # provisioning with no pod, or holding a pod its status releases — and any number of them leave
    # the counted env alone under the cap of 2, so a create is admitted.
    service, store, cache = _gate_service(config, settings, metadata_store)
    write_env(metadata_store, "e-run", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    cache.set_pod("e-run", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    for i in range(3):
        write_env(metadata_store, f"e-exempt{i}", "pvginkel/X", manifest=EXEMPT_MANIFEST)
        cache.set_pod(f"e-exempt{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    write_env(metadata_store, "e-exempt-new", "pvginkel/X", manifest=EXEMPT_MANIFEST)
    write_env(
        metadata_store, "e-exempt-gone", "pvginkel/X", op=EnvOp.stop, manifest=EXEMPT_MANIFEST
    )
    cache.set_pod(
        "e-exempt-gone",
        LivePod(phase="Running", ready=True, deleting=True, node_name="srvk8s4"),
    )
    assert store.get("e-exempt-new").status.counts_against_admission

    assert service.check_admission() is False
    # …and each of the five is still an env on the node, reported beside the count.
    assert service._slot_counts_on("srvk8s4") == (1, 0, 5)


def test_a_create_is_held_to_the_count_whatever_the_exempt_envs(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V09: a create hands the gate no env — the checkout that would carry the key does not exist
    # yet — so it is refused at the cap like any other.
    service, _store, _cache = _exempt_on_a_full_node(config, settings, metadata_store)
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.model_dump(by_alias=True)["runningEnvironments"] == 2


def test_an_exempt_env_is_still_refused_on_an_uncapped_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V14 / D140: the exemption skips the count only. A node with no `maxEnvironments` entry is a
    # configuration fault, and the exempt env meets the same node-only refusal as any other.
    uncapped = config.model_copy(update={"nodes": {}})
    service, store, _cache = _exempt_on_a_full_node(uncapped, settings, metadata_store)
    for overflow in (False, True):
        with pytest.raises(ProblemException) as exc:
            service.check_admission(env=store.get("e-exempt"), overflow=overflow)
        problem = exc.value.problem
        assert (problem.status, problem.type) == (409, "admission-blocked")
        assert problem.model_dump(by_alias=True)["node"] == "srvk8s4"
        assert "runningEnvironments" not in problem.model_dump(by_alias=True)


def _exempt_beside_a_full_node(metadata_store: MetadataStore, cache: LiveCache) -> None:
    """Beside whatever fills the node: two exempt envs on srvk8s4 — one of them on an overflow
    lease from before its manifest set the key — and two that are not on it: one stopped with no
    pod, one whose pod is on another node."""
    write_env(metadata_store, "e-exempt", "pvginkel/X", manifest=EXEMPT_MANIFEST)
    cache.set_pod("e-exempt", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    write_env(metadata_store, "e-exempt-leased", "pvginkel/X", manifest=EXEMPT_MANIFEST)
    cache.set_pod(
        "e-exempt-leased",
        LivePod(phase="Running", ready=True, node_name="srvk8s4", overflow_lease="t-nightly"),
    )
    write_env(
        metadata_store, "e-exempt-stopped", "pvginkel/X", op=EnvOp.stop, manifest=EXEMPT_MANIFEST
    )
    write_env(metadata_store, "e-exempt-elsewhere", "pvginkel/X", manifest=EXEMPT_MANIFEST)
    cache.set_pod("e-exempt-elsewhere", LivePod(phase="Running", ready=True, node_name="srvk8s9"))


def test_the_at_cap_refusal_reports_the_exempt_envs_beside_the_count(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11: the refusal carries how many exempt envs on the node would otherwise hold a slot —
    # neither in the count nor in the overflow in use, a lease notwithstanding.
    service, _store, cache = _gate_service(_with_overflow(config, 2), settings, metadata_store)
    for i in range(2):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    _exempt_beside_a_full_node(metadata_store, cache)

    with pytest.raises(ProblemException) as exc:
        service.check_admission()

    extra = exc.value.problem.model_dump(by_alias=True)
    assert (
        extra["runningEnvironments"],
        extra["maxEnvironments"],
        extra["overflowEnvironments"],
        extra["exemptEnvironments"],
    ) == (2, 2, 0, 2)


def test_target_node_unmatched_raises(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    bare = SimpleNamespace(metadata=SimpleNamespace(name="other", labels={}), status=None)
    k8s = K8sClient(settings.namespace, FakeCoreV1(nodes=[bare]), FakeMetricsV1())
    service = CapacityService(
        config,
        settings,
        make_store(config, settings, metadata_store, LiveCache(), WorkerStatusCache()),
        k8s,
    )
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.status == 500


# --- an empty placement: the controller's own node ---------------------------------------


def _unlabelled(name: str) -> SimpleNamespace:
    return SimpleNamespace(metadata=SimpleNamespace(name=name, labels={}), status=None)


def _unplaced_service(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[CapacityService, LiveCache]:
    """The gate of a deployment that configures no placement labels, over two nodes that carry none.
    The controller's own is the second, so an answer off the node list would name the other."""
    config = config.model_copy(update={"placement": PlacementConfig()})
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    nodes = [_unlabelled("node-a"), _unlabelled("srvk8s4")]
    k8s = K8sClient(settings.namespace, FakeCoreV1(nodes=nodes), FakeMetricsV1())
    return CapacityService(config, settings, store, k8s), cache


def test_an_empty_placement_targets_the_controllers_own_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service, _cache = _unplaced_service(config, settings, metadata_store)
    assert service.target_node() == "srvk8s4"


def test_an_empty_placement_is_held_to_the_controllers_own_nodes_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service, cache = _unplaced_service(config, settings, metadata_store)
    service.check_admission()
    for i in range(2):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    extra = exc.value.problem.model_dump(by_alias=True)
    assert (extra["node"], extra["maxEnvironments"]) == ("srvk8s4", 2)


@pytest.mark.parametrize("node_name", [None, ""])
def test_an_empty_placement_is_refused_by_a_controller_that_does_not_know_its_node(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    node_name: str | None,
) -> None:
    service, _cache = _unplaced_service(
        config, replace(settings, node_name=node_name), metadata_store
    )
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.status == 500
    assert exc.value.problem.title == "controller node name is not configured"


# --- defaultMaxEnvironments: the cap of a node without an entry of its own ---------------


def _with_default_cap(
    config: ControllerConfig, default: int, nodes: dict[str, int] | None = None
) -> ControllerConfig:
    """``config`` with the default cap and, in place of its ``nodes``, the caps named."""
    entries = {name: NodeConfig(max_environments=cap) for name, cap in (nodes or {}).items()}
    return config.model_copy(update={"nodes": entries, "default_max_environments": default})


def test_the_default_cap_admits_up_to_its_number_on_a_node_without_an_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    config = _with_default_cap(config, 3, {"some-other-node": 1})
    service = _service(config, settings, metadata_store, running=2)
    service.check_admission()


def test_the_default_cap_refuses_at_its_number_and_the_view_reports_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The at-cap refusal and not the uncapped one: it carries the numbers, the default as the cap.
    service = _service(_with_default_cap(config, 3), settings, metadata_store, running=3)
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    problem = exc.value.problem
    assert (problem.status, problem.type) == (409, "admission-blocked")
    assert problem.title == "node srvk8s4 is at its environment limit"
    extra = problem.model_dump(by_alias=True)
    assert (extra["runningEnvironments"], extra["maxEnvironments"]) == (3, 3)
    view = service.capacity()
    assert (view.running_environments, view.max_environments) == (3, 3)


@pytest.mark.parametrize(("own", "default"), [(1, 5), (5, 1), (0, 5)])
def test_a_nodes_own_entry_goes_before_the_default_cap(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    own: int,
    default: int,
) -> None:
    config = _with_default_cap(config, default, {"srvk8s4": own})
    service = _service(config, settings, metadata_store, running=own)
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.model_dump(by_alias=True)["maxEnvironments"] == own
    assert service.capacity().max_environments == own


@pytest.mark.parametrize(("running", "overflowing"), [(2, False), (3, True), (4, True)])
def test_the_overflow_allowance_stands_above_the_default_cap(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    running: int,
    overflowing: bool,
) -> None:
    config = _with_overflow(_with_default_cap(config, 3), 2)
    service = _service(config, settings, metadata_store, running=running)
    assert service.check_admission(overflow=True) is overflowing


def test_the_overflow_allowance_above_the_default_cap_ends_at_the_overflow_slots(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    config = _with_overflow(_with_default_cap(config, 3), 2)
    service = _service(config, settings, metadata_store, running=5)
    with pytest.raises(ProblemException) as exc:
        service.check_admission(overflow=True)
    assert exc.value.problem.model_dump(by_alias=True)["maxEnvironments"] == 3


def test_the_uncapped_refusal_names_both_keys_that_would_cap_the_node(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(config.model_copy(update={"nodes": {}}), settings, metadata_store, running=0)
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    detail = exc.value.problem.detail
    assert detail is not None
    assert "controllerConfig.nodes.srvk8s4.maxEnvironments" in detail
    assert "controllerConfig.defaultMaxEnvironments" in detail


# --- the /capacity view: measured usage + pod-spec committed limits (slice 086, D190) ----


def _capacity_service(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    core: FakeCoreV1 | None = None,
    metrics: FakeMetricsV1 | None = None,
) -> tuple[CapacityService, FakeCoreV1, LiveCache]:
    core = core or FakeCoreV1()
    metrics = metrics or FakeMetricsV1()
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    k8s = K8sClient(settings.namespace, core, metrics)
    return CapacityService(config, settings, store, k8s), core, cache


def _container(name: str, memory: str | None = None) -> dict[str, Any]:
    container: dict[str, Any] = {"name": name}
    if memory is not None:
        container["resources"] = {"limits": {"memory": memory}}
    return container


def _env_with_pod(
    metadata_store: MetadataStore,
    cache: LiveCache,
    core: FakeCoreV1,
    env_id: str,
    *,
    containers: list[dict[str, Any]],
    init_containers: list[dict[str, Any]] | None = None,
    init_key: str = "initContainers",
    op: EnvOp = EnvOp.create,
    phase: str = "Running",
    ready: bool = True,
    manifest: dict[str, Any] = SAMPLE_MANIFEST,
) -> None:
    # `op`/`phase`/`ready` are what the env's status derives from (`status.derive_status`), and the
    # pod has to reach BOTH readers: the live cache drives the status, the fake cluster's pod
    # object drives the committed sum.
    write_env(metadata_store, env_id, "pvginkel/A", op=op, manifest=manifest)
    cache.set_pod(env_id, LivePod(phase=phase, ready=ready, node_name="srvk8s4"))
    pod = seed_pod(core, env_id, phase=phase, ready=ready)
    pod["spec"]["containers"] = containers
    if init_containers is not None:
        pod["spec"][init_key] = init_containers


@pytest.mark.parametrize("init_key", ["initContainers", "init_containers"])
def test_committed_sums_every_container_in_the_live_pod_spec(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, init_key: str
) -> None:
    # V20 — the undercount regression: the dev container (8Gi, the profile limit) PLUS the native
    # init/sidecar containers, so the figure is strictly greater than the profile limit alone.
    # Both spellings are load-bearing, so the regression is pinned against both: `_get` walks
    # keys/attributes literally with no case conversion, the dict-shaped fake carries the wire's
    # `initContainers`, and prod reads a `V1PodSpec` model object whose attribute is
    # `init_containers` — that second spelling is the one the cluster actually exercises.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(
        metadata_store,
        cache,
        core,
        "e-1",
        containers=[_container("dev", "8Gi")],
        init_containers=[_container("postgres", "1Gi"), _container("esp-idf", "512Mi")],
        init_key=init_key,
    )
    view = service.capacity()
    assert view.committed_memory == "9728Mi"  # 8Gi + 1Gi + 512Mi
    assert parse_quantity(view.committed_memory) > parse_quantity("8Gi")
    assert view.environments[0].committed_memory == "9728Mi"


def test_header_usage_is_whole_node_and_may_exceed_the_env_rows(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V19/R4: the header is the WHOLE node's usage (NodeMetrics) — system pods, the controller,
    # samba included — so exceeding the sum of the env rows is intended. Do not "fix" this by
    # summing the rows.
    metrics = FakeMetricsV1(node_usage={"srvk8s4": "21Gi"}, pod_usage={"e-1": ["1Gi"]})
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    assert view.used_memory == "21Gi"
    assert view.environments[0].used_memory == "1Gi"
    rows_total = sum(
        parse_quantity(row.used_memory) for row in view.environments if row.used_memory is not None
    )
    assert parse_quantity(view.used_memory) > rows_total


def test_a_container_without_a_limit_contributes_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The run-to-completion home-seed init declares no `resources` at all, and a limit the
    # controller cannot parse is a value the cluster reported — neither may 500 the view.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(
        metadata_store,
        cache,
        core,
        "e-1",
        containers=[_container("dev", "8Gi")],
        init_containers=[_container("home-seed"), _container("broken", "not-a-quantity")],
    )
    view = service.capacity()
    assert view.committed_memory == "8Gi"
    assert view.environments[0].committed_memory == "8Gi"


def test_an_env_without_a_pod_falls_back_to_the_profile_limit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R5: a stopped env has no pod, so its row reports the profile limit as its prospective size
    # — and it does NOT count toward the header's committed total. The same holds for an
    # admission-counting env whose pod does not exist yet (provisioning).
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(
        metadata_store,
        cache,
        core,
        "e-run",
        containers=[_container("dev", "8Gi")],
        init_containers=[_container("postgres", "1Gi")],
    )
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, "e-new", "pvginkel/C", manifest=SAMPLE_MANIFEST)  # no pod yet
    view = service.capacity()
    assert view.committed_memory == "9Gi"  # only e-run's pod counts
    rows = {row.env_id: row for row in view.environments}
    assert rows["e-stop"].status.value == "stopped"
    assert rows["e-stop"].committed_memory == "8Gi"  # the profile limit
    assert rows["e-stop"].used_memory is None
    assert rows["e-new"].status.counts_against_admission  # provisioning — and still no pod
    assert rows["e-new"].committed_memory == "8Gi"
    assert rows["e-new"].used_memory is None


@pytest.mark.parametrize(
    ("op", "phase", "ready", "expected_status"),
    [
        (EnvOp.create, "Failed", False, "error"),
        (EnvOp.stop, "Running", True, "stopping"),
    ],
)
def test_a_non_counting_env_with_a_live_pod_counts_toward_the_header_total(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    op: EnvOp,
    phase: str,
    ready: bool,
    expected_status: str,
) -> None:
    # R2/#410, the other half of the fallback above: a non-counting env can still HOLD a pod — a
    # failed env's corpse is still scheduled, and a stopping env's pod is still being torn down —
    # and that pod holds real memory on the node whatever the status says. One union
    # (`_on_the_node`) gates the header total and, for a non-exempt env, the admission slot alike,
    # which is what closes the mismatch #410 names: accounting keyed off status, memory keyed off
    # pods.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-run", containers=[_container("dev", "8Gi")])
    _env_with_pod(
        metadata_store,
        cache,
        core,
        "e-idle",
        containers=[_container("dev", "8Gi")],
        init_containers=[_container("postgres", "1Gi")],
        op=op,
        phase=phase,
        ready=ready,
    )
    view = service.capacity()
    assert view.committed_memory == "17Gi"  # e-run's 8Gi + e-idle's pod, which is still scheduled
    rows = {row.env_id: row for row in view.environments}
    assert rows["e-idle"].status.value == expected_status
    assert not rows["e-idle"].status.counts_against_admission  # …and it contributes anyway
    assert rows["e-idle"].committed_memory == "9Gi"  # its own pod, summed and unfiltered


def test_an_exempt_envs_pod_counts_toward_the_header_total_but_holds_no_slot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V20 / review r1 A1: the exempt env's pod is memory the node really carries, so it is in
    # `committedMemory`; only the slot count `runningEnvironments` leaves it out.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-run", containers=[_container("dev", "8Gi")])
    _env_with_pod(
        metadata_store,
        cache,
        core,
        "e-exempt",
        containers=[_container("dev", "1Gi")],
        manifest=EXEMPT_MANIFEST,
    )
    view = service.capacity()
    assert view.committed_memory == "9Gi"
    assert view.running_environments == 1


def test_env_usage_comes_from_its_own_pod_sample(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A pod the metrics API holds no sample for gets null usage with its committed figure intact
    # — an available-but-incomplete mapping is not a failure.
    metrics = FakeMetricsV1(pod_usage={"e-1": ["512Mi", "256Mi"]})
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    _env_with_pod(metadata_store, cache, core, "e-2", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    rows = {row.env_id: row for row in view.environments}
    assert rows["e-1"].used_memory == "768Mi"  # summed over the pod's containers at the seam
    assert rows["e-2"].used_memory is None
    assert rows["e-2"].committed_memory == "8Gi"


def test_a_sample_for_a_pod_that_is_no_envs_pod_is_ignored(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    metrics = FakeMetricsV1(pod_usage={"some-other-agent": ["4Gi"]})
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    assert [row.env_id for row in view.environments] == ["e-1"]
    assert view.environments[0].used_memory is None
    assert view.committed_memory == "8Gi"


def test_metrics_unavailable_degrades_every_usage_field_to_null(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R7/CT-07: the day-one state — the chart's RBAC grant is pushed but not deployed, so both
    # tiers 403. The view still answers with allocatable, committed and the per-env limits.
    failure = _api_exception(403)
    metrics = FakeMetricsV1(node_error=failure, pod_error=failure)
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    assert view.used_memory is None
    assert view.environments[0].used_memory is None
    assert view.allocatable_memory == "64Gi"
    assert view.committed_memory == "8Gi"
    assert view.environments[0].committed_memory == "8Gi"


def test_a_node_tier_failure_nulls_only_the_header_usage(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-13: the two tiers fail independently — a NodeMetrics failure does not touch the rows.
    metrics = FakeMetricsV1(pod_usage={"e-1": ["1Gi"]}, node_error=_api_exception(503))
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    assert view.used_memory is None
    assert view.environments[0].used_memory == "1Gi"
    assert view.committed_memory == "8Gi"


def test_a_pod_tier_failure_nulls_only_the_row_usage(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-13, the other half — and NOT expressible as an empty pod_usage, which is an available
    # read with no samples (CT-16).
    metrics = FakeMetricsV1(node_usage={"srvk8s4": "21Gi"}, pod_error=_api_exception(503))
    service, core, cache = _capacity_service(config, settings, metadata_store, metrics=metrics)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    view = service.capacity()
    assert view.used_memory == "21Gi"
    assert view.environments[0].used_memory is None
    assert view.committed_memory == "8Gi"


def test_a_failing_pod_spec_read_fails_the_request(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-18: the live-pod-spec list is a core-apiserver read, not a metrics read — it keeps the
    # failing posture (like read_node), visibly distinct from the metrics-unavailable 200 above.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _api_exception(503)

    core.list_namespaced_pod = _boom
    with pytest.raises(ApiException):
        service.capacity()


def test_admission_survives_a_corrupt_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Admission counts through the same `store.list()` the baseline walks, so one poison record on
    # the share used to take the gate — and with it every create/start — down with it. The repaired
    # env carries no special admission weight: it is `error` AND pod-less, so it holds no slot under
    # either term of the union — a repaired record that still had a pod would.
    service = _service(config, settings, metadata_store, running=1)  # cap is 2
    write_corrupt_env(metadata_store, "e-poison")

    service.check_admission()  # 1 running + 1 errored < 2 → still admits


def test_the_capacity_view_shows_a_repaired_env_by_construction(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The quarantine makes the poison record a REAL env, so the read-only capacity view carries it
    # with no change made for it specifically — it is simply an env with no live pod.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    write_corrupt_env(metadata_store, "e-poison")

    view = service.capacity()

    assert sorted(e.env_id for e in view.environments) == ["e-1", "e-poison"]


# --- the admission pair on the view (slice 155 R3) ---------------------------------------


def test_the_view_counts_slots_not_rows(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The numerator is the gate's own predicate, so a stopped pod-less env is a ROW that holds no
    # slot: the two figures differ, and the row count is the wrong one.
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)

    view = service.capacity()

    assert len(view.environments) == 2
    assert view.running_environments == 1
    assert view.max_environments == 2  # SAMPLE_CONFIG's cap for srvk8s4


def test_the_views_count_is_the_figure_the_gate_refuses_on(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One predicate, two readers: at the cap the view reports n == m and a create is refused, so
    # the screen cannot say there is room while the gate says there is none.
    service = _service(config, settings, metadata_store, running=2)  # at the cap of 2

    view = service.capacity()

    assert (view.running_environments, view.max_environments) == (2, 2)
    with pytest.raises(ProblemException):
        service.check_admission()


def test_an_uncapped_node_renders_a_count_with_no_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D140: no `maxEnvironments` entry is the state the gate refuses everything in, not an
    # unlimited node. The view carries the absence as null and still answers with the count.
    config = config.model_copy(update={"nodes": {}})
    service, core, cache = _capacity_service(config, settings, metadata_store)
    _env_with_pod(metadata_store, cache, core, "e-1", containers=[_container("dev", "8Gi")])

    view = service.capacity()

    assert view.max_environments is None
    assert view.running_environments == 1


def test_an_empty_node_reports_zero_against_its_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service, _core, _cache = _capacity_service(config, settings, metadata_store)

    view = service.capacity()

    assert (view.running_environments, view.max_environments) == (0, 2)
    assert (view.overflow_environments, view.overflow_slots) == (0, 0)
    assert view.exempt_environments == 0


def test_the_view_reports_the_overflow_in_use_and_the_budget(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 240 (V16): the same figures the at-cap refusal carries, from the same count — a leased
    # env is one of the running slots, and the budget is the deployment's timers.overflowSlots.
    service, _core, cache = _capacity_service(_with_overflow(config, 2), settings, metadata_store)
    for i in range(2):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    _add_leased(metadata_store, cache, "e-leased")

    view = service.capacity()

    assert (
        view.running_environments,
        view.max_environments,
        view.overflow_environments,
        view.overflow_slots,
    ) == (3, 2, 1, 2)


def test_the_view_reports_the_exempt_envs_beside_the_count(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11: the same figure the at-cap refusal carries, from the same count — and the count it sits
    # beside leaves every exempt env out.
    service, _core, cache = _capacity_service(_with_overflow(config, 2), settings, metadata_store)
    write_env(metadata_store, "e-run", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    cache.set_pod("e-run", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    _exempt_beside_a_full_node(metadata_store, cache)

    view = service.capacity()

    assert (
        view.running_environments,
        view.overflow_environments,
        view.exempt_environments,
    ) == (1, 0, 2)
