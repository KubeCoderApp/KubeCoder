"""CN-08 (TS-CN-08) — the importable controller-app builder's bot-facing Mode-B branch.

``build_controller_app`` ships in ``src`` so a sibling subproject (the bot) can drive the real
controller app in-process. Mode A (``metadata_store=``) is exercised by the ``_client_ctx``-routed
``test_api.py`` tests; this module covers the exact path the bot consumes — Mode B (``root=``)
driven over an httpx ``ASGITransport`` — plus the both/neither usage-error guard.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.testing import (
    SAMPLE_MANIFEST,
    FakeCoreV1,
    build_controller_app,
    write_env,
)

AUTH = {"Authorization": "Bearer test-token"}


def test_root_mode_app_drives_in_process(tmp_path: Path) -> None:
    # TS-CN-08-02: build_controller_app(root=tmp_path) yields a working app — seed an env on the
    # synthesized store, then drive it in-process over httpx ASGITransport with AUTH and get the
    # seeded env back (200). This is exactly the bot's in-process usage.
    built = build_controller_app(root=tmp_path)
    assert isinstance(built.core, FakeCoreV1)
    write_env(
        built.metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        manifest=SAMPLE_MANIFEST,
    )

    async def drive() -> httpx.Response:
        transport = httpx.ASGITransport(app=built.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/environments", headers=AUTH)

    resp = asyncio.run(drive())
    assert resp.status_code == 200
    repos = {item["repo"] for item in resp.json()["items"]}
    assert "pvginkel/DesignAssistant" in repos


def test_root_mode_requires_auth(tmp_path: Path) -> None:
    # A missing bearer is still rejected through the in-process ASGI path (the synthesized settings
    # carry the test bearer, so the guard is live).
    built = build_controller_app(root=tmp_path)

    async def drive() -> httpx.Response:
        transport = httpx.ASGITransport(app=built.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/environments")

    assert asyncio.run(drive()).status_code == 401


def test_both_modes_is_usage_error(tmp_path: Path) -> None:
    # TS-CN-08-03: passing BOTH metadata_store= and root= is a usage error → ValueError.
    with pytest.raises(ValueError):
        build_controller_app(metadata_store=MetadataStore(tmp_path / "zfs"), root=tmp_path)


def test_neither_mode_is_usage_error() -> None:
    # TS-CN-08-03: passing NEITHER metadata_store= nor root= is a usage error → ValueError.
    with pytest.raises(ValueError):
        build_controller_app()


# --- FakeCoreV1: one pod collection, two views that cannot disagree (slice 082) ---------


def test_a_fixture_seeded_pod_is_visible_to_both_the_list_and_the_get() -> None:
    # The trap this closes: the watch lists `pods`, while an imperative get reads `pods_named`. A
    # `FakeCoreV1(pods=[…])` fixture used to show the watch a pod that `get_pod` then 404'd on — so
    # the pod-alive marker's confirming read would silently see "gone" and never stamp, and a
    # suppression test in a later task (whose detector GATES on the marker) would pass vacuously.
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.testing import seed_pod
    from kubecoder_controller.watch import env_id_of

    core = FakeCoreV1()
    seed_pod(core, "proj-abc123")
    k8s = K8sClient("kubecoder-prd", core, None, None)

    listed = [env_id_of(pod) for pod in k8s.list_pods()]
    got = k8s.get_pod("proj-abc123")

    assert listed == ["proj-abc123"]  # the watch sees it…
    assert got is not None  # …and so does the imperative read


def test_a_pod_created_through_the_write_path_is_listed_too() -> None:
    # The other direction of the same union: a pod created through the write path is a pod in the
    # cluster, so the watch's list must show it (mirroring list_namespaced_service).
    from kubecoder_controller.k8s import K8sClient

    core = FakeCoreV1()
    k8s = K8sClient("kubecoder-prd", core, None, None)
    core.create_namespaced_pod("kubecoder-prd", {"metadata": {"name": "proj-abc123"}})

    assert len(k8s.list_pods()) == 1
    assert k8s.get_pod("proj-abc123") is not None


def test_deleting_a_fixture_seeded_pod_removes_it_from_both_views() -> None:
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.testing import seed_pod

    core = FakeCoreV1()
    seed_pod(core, "proj-abc123")
    k8s = K8sClient("kubecoder-prd", core, None, None)

    k8s.delete_pod("proj-abc123")

    assert k8s.list_pods() == []
    assert k8s.get_pod("proj-abc123") is None


# --- the metrics fake is reachable through the wiring helpers (slice 086) ----------------


def test_seeded_metrics_usage_reaches_the_context_k8s_client(tmp_path: Path) -> None:
    # A consumer seeds real memory usage the same way it seeds pods: hand make_context a
    # FakeMetricsV1 and the context's REAL K8sClient reads it back. Without this the metrics seam
    # would only be drivable by constructing a K8sClient by hand, and no test of the capacity view
    # could show a usage figure.
    from kubecoder_controller.config import ControllerConfig
    from kubecoder_controller.testing import (
        SAMPLE_CONFIG,
        FakeMetricsV1,
        make_context,
        sample_settings,
    )

    store = MetadataStore(tmp_path / "zfs")
    settings = sample_settings(store.root)
    metrics = FakeMetricsV1(
        node_usage={"srvk8s4": "4Gi"}, pod_usage={"proj-abc123": ["512Mi", "256Mi"]}
    )

    context = make_context(
        ControllerConfig.model_validate(SAMPLE_CONFIG), settings, store, metrics_v1=metrics
    )

    assert context.k8s.read_node_memory_usage("srvk8s4") == 4 * 1024**3
    assert context.k8s.list_pod_memory_usage() == {"proj-abc123": 768 * 1024**2}


def test_the_default_context_serves_a_metrics_api_that_answers(tmp_path: Path) -> None:
    # The default fake is the HEALTHY cluster (a node sample beside FakeCoreV1's default node's
    # allocatable), so a test that does not care about usage is not silently driving the
    # metrics-unavailable path.
    built = build_controller_app(root=tmp_path)

    assert built.context.k8s.read_node_memory_usage("srvk8s4") is not None
    assert built.context.k8s.list_pod_memory_usage() == {}
