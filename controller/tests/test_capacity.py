from __future__ import annotations

from types import SimpleNamespace

import pytest

from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.store import EnvironmentStore

from .conftest import SAMPLE_MANIFEST, FakeCoreV1, write_env


def _node(memory: str) -> SimpleNamespace:
    return SimpleNamespace(status=SimpleNamespace(allocatable={"memory": memory}))


def _setup(config, settings, metadata_store, *, node_memory: str):
    cache = LiveCache()
    store = EnvironmentStore(config, settings, metadata_store, cache)
    # one running env (8Gi from the profile), one stopped env (counts zero)
    write_env(metadata_store, "e-run", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, "e-stop", "pvginkel/B", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    cache.set_pod("e-run", LivePod(phase="Running", ready=True))
    k8s = K8sClient(settings.namespace, FakeCoreV1(node=_node(node_memory)))
    return CapacityService(config, settings, store, k8s)


def test_capacity_view(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _setup(config, settings, metadata_store, node_memory="64Gi")
    view = service.capacity()
    assert view.node == "srvk8s4"
    assert view.allocatable_memory == "64Gi"
    assert view.running_total_memory == "8Gi"  # only e-run counts
    assert view.available_memory == "56Gi"
    assert {e.env_id for e in view.environments} == {"e-run", "e-stop"}


def test_admission_allows_within_capacity(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _setup(config, settings, metadata_store, node_memory="64Gi")
    service.check_admission("8Gi")  # 8 (running) + 8 (requested) <= 64 → ok


def test_admission_blocks_over_capacity(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    service = _setup(config, settings, metadata_store, node_memory="10Gi")
    with pytest.raises(ProblemException) as exc:
        service.check_admission("8Gi")  # 8 + 8 = 16 > 10
    problem = exc.value.problem
    assert problem.status == 409
    assert problem.type == "admission-blocked"
    extra = problem.model_dump(by_alias=True)
    assert extra["requestedMemory"] == "8Gi"
    assert extra["runningTotalMemory"] == "8Gi"
    assert extra["allocatableMemory"] == "10Gi"


def test_capacity_requires_node_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    settings = Settings(
        config_path=settings.config_path,
        namespace=settings.namespace,
        node_name=None,
        api_token=settings.api_token,
        github_token=settings.github_token,
        catalog_secret_name=settings.catalog_secret_name,
    )
    store = EnvironmentStore(config, settings, metadata_store, LiveCache())
    service = CapacityService(config, settings, store, K8sClient("ns", FakeCoreV1()))
    with pytest.raises(ProblemException) as exc:
        service.capacity()
    assert exc.value.problem.status == 500
