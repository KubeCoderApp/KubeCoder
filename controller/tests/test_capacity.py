from __future__ import annotations

from types import SimpleNamespace

import pytest

from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.store import EnvironmentStore

from .conftest import SAMPLE_MANIFEST, FakeCoreV1, write_env


def _service(config, settings, metadata_store, *, running: int) -> CapacityService:
    cache = LiveCache()
    store = EnvironmentStore(config, settings, metadata_store, cache, WorkerStatusCache())
    for i in range(running):
        write_env(metadata_store, f"e-run{i}", "pvginkel/A", manifest=SAMPLE_MANIFEST)
        cache.set_pod(f"e-run{i}", LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    # a stopped env never counts against the gate
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    # default node srvk8s4 + placement labels
    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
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


def test_admission_no_limit_configured_admits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    config = config.model_copy(update={"nodes": {}})  # no cap for the node
    service = _service(config, settings, metadata_store, running=5)
    service.check_admission()  # nothing configured → admit (warns)


def test_target_node_unmatched_raises(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    bare = SimpleNamespace(metadata=SimpleNamespace(name="other", labels={}), status=None)
    k8s = K8sClient(settings.namespace, FakeCoreV1(nodes=[bare]), None)
    service = CapacityService(
        config,
        settings,
        EnvironmentStore(
            config, settings, metadata_store, LiveCache(), WorkerStatusCache()
        ),
        k8s,
    )
    with pytest.raises(ProblemException) as exc:
        service.check_admission()
    assert exc.value.problem.status == 500


def test_capacity_view_memory_informational(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _service(config, settings, metadata_store, running=1)
    view = service.capacity()
    assert view.node == "srvk8s4"
    assert view.allocatable_memory == "64Gi"  # read_node default
    assert view.running_total_memory == "8Gi"  # one running env
