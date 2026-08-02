from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes.client.rest import ApiException

from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.quantity import parse_quantity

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


def _service(config, settings, metadata_store, *, running: int) -> CapacityService:
    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    for i in range(running):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    # a stopped env never counts against the gate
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
    service.check_admission(exclude_env_id="e-run0")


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
        service.check_admission(exclude_env_id="e-run0")
    assert exc.value.problem.status == 409


def test_target_node_unmatched_raises(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    bare = SimpleNamespace(metadata=SimpleNamespace(name="other", labels={}), status=None)
    k8s = K8sClient(settings.namespace, FakeCoreV1(nodes=[bare]), FakeMetricsV1())
    service = CapacityService(
        config,
        settings,
        make_store(
            config, settings, metadata_store, LiveCache(), WorkerStatusCache()
        ),
        k8s,
    )
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.status == 500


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
) -> None:
    # `op`/`phase`/`ready` are what the env's status derives from (`status.derive_status`), and the
    # pod has to reach BOTH readers: the live cache drives the status, the fake cluster's pod
    # object drives the committed sum.
    write_env(metadata_store, env_id, "pvginkel/A", op=op, manifest=SAMPLE_MANIFEST)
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
        parse_quantity(row.used_memory)
        for row in view.environments
        if row.used_memory is not None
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
def test_a_non_counting_env_with_a_live_pod_stays_out_of_the_header_total(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    op: EnvOp,
    phase: str,
    ready: bool,
    expected_status: str,
) -> None:
    # R5, the other half of the fallback above: a non-counting env can still HOLD a pod — a failed
    # env's corpse is still scheduled, and a stopping env's pod is still being torn down — so it is
    # the header total's `counts_against_admission` guard, not the absence of a pod, that keeps
    # those limits out of `committedMemory`. The row itself is per-env and unfiltered: it reports
    # the pod the env has, whatever its status.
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
    assert view.committed_memory == "8Gi"  # only e-run's pod counts
    rows = {row.env_id: row for row in view.environments}
    assert rows["e-idle"].status.value == expected_status
    assert not rows["e-idle"].status.counts_against_admission
    assert rows["e-idle"].committed_memory == "9Gi"  # its own pod, summed and unfiltered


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
    # env carries no special admission weight: `error` is not in counts_against_admission, so it
    # releases its slot exactly as any other error env does (D013 unchanged).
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
