from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CONTENT_SHA256_HEADER,
    ImageCarrierKind,
    Manifest,
    ProblemType,
    ProjectCommandResult,
    RepoItem,
    SessionOpResult,
    SessionStartRequest,
    SessionState,
    TunnelState,
    TunnelStatus,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.auth import credential_digest
from kubecoder_controller.client_enrollment import PendingEnrollments
from kubecoder_controller.config import (
    ControllerConfig,
    DigestRegistryConfig,
    PlacementConfig,
    SambaConfig,
    Settings,
)
from kubecoder_controller.constants import CATALOG_IMAGE_VOLUMES_ANNOTATION
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.errors import INTERNAL_DETAIL, INTERNAL_TITLE, ProblemException
from kubecoder_controller.live import DigestPin, LivePod, LiveService, live_pod_from_obj
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.notification_cursors import NotificationCursorStore
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.sessions import open_response_stream
from kubecoder_controller.testing import build_controller_app
from kubecoder_controller.worker_client import WorkerClient, WorkerUnreachable

from .conftest import (
    CATALOG_SECRET_NAME,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    SECRET_SERVICE_BLOCK,
    SSHD_CONFIG_BLOCK,
    ControllerApp,
    DeferredExecutor,
    FakeCoreV1,
    FakeMetricsV1,
    FakeRegistry,
    _api_exception,
    drive_sse,
    fake_secret_catalog,
    git_checkout,
    make_context,
    parked_watch,
    sample_digest,
    seed_secret_catalog,
    seed_worker_status,
    session_view,
    write_env,
)

AUTH = {"Authorization": "Bearer test-token"}


def _client_ctx(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, ControllerContext]:
    # CN-08: route the existing client builder through build_controller_app's Mode-A
    # (metadata_store=) branch, so the ~19 _client_ctx-routed tests exercise the shipped helper.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    return TestClient(built.app), built.context


@pytest.fixture
def client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> TestClient:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    repo_items = [
        RepoItem(
            repo="pvginkel/DesignAssistant",
            namespace="pvginkel",
            name="DesignAssistant",
            last_activity_at=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        RepoItem(repo="netide/Thing", namespace="netide", name="Thing"),
    ]
    context = make_context(
        config, settings, metadata_store, core_v1=FakeCoreV1(), repo_items=repo_items
    )
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    # No `with` → lifespan/watch threads do not run; we drive the cache directly.
    return TestClient(create_app(context))


def test_healthz_is_open(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}


def test_auth_required(client: TestClient) -> None:
    assert client.get("/environments").status_code == 401
    assert client.get("/environments", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_list_and_get_environments(client: TestClient) -> None:
    resp = client.get("/environments", headers=AUTH)
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    env = items[0]
    assert env["envId"] == "pvginkel-da-abc"
    assert env["status"] == "running"
    assert env["capabilities"]["github"]["level"] == "rw"
    assert env["endpoints"] == {  # no Service in cache yet
        "host": f"{env['envId']}.home",
        "dnsName": f"{env['envId']}.home",
        "loadBalancerIP": None,
    }

    assert resp.json()["unprojectable"] == []  # a fleet the controller projected whole

    one = client.get("/environments/pvginkel-da-abc", headers=AUTH)
    assert one.status_code == 200 and one.json()["repo"] == "pvginkel/DesignAssistant"


def test_get_unknown_environment_404(client: TestClient) -> None:
    resp = client.get("/environments/ghost", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"
    assert resp.headers["content-type"].startswith("application/problem+json")


def test_list_environments_names_the_env_it_could_not_project(
    client: TestClient, metadata_store: MetadataStore
) -> None:
    # #778: the fleet route answers its own envelope so a one-shot read fault leaves `items`
    # NAMED. A client's departure diff subtracts this class; dropping the env silently is what
    # turned a read fault into a terminal "Deleted".
    path = metadata_store.metadata_path("pvginkel-da-abc")
    path.chmod(0o000)
    try:
        resp = client.get("/environments", headers=AUTH)
    finally:
        path.chmod(0o600)

    assert resp.status_code == 200
    assert resp.json() == {"items": [], "unprojectable": ["pvginkel-da-abc"]}
    # One-shot: the next fetch carries the env again and names nothing.
    assert client.get("/environments", headers=AUTH).json()["unprojectable"] == []


def test_get_unreadable_environment_is_a_retryable_fault_not_a_404(
    client: TestClient, metadata_store: MetadataStore
) -> None:
    # The single-env route made the same collapse: a record still on the share answered "no such
    # env". `404` keeps that meaning alone, and the read fault names itself as retryable.
    path = metadata_store.metadata_path("pvginkel-da-abc")
    path.chmod(0o000)
    try:
        resp = client.get("/environments/pvginkel-da-abc", headers=AUTH)
    finally:
        path.chmod(0o600)

    assert resp.status_code == 503
    body = resp.json()
    assert body["type"] == "environment-unreadable"
    assert "pvginkel-da-abc" in body["title"]
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert client.get("/environments/pvginkel-da-abc", headers=AUTH).status_code == 200


# --- the image-drift read: which containers run an older image than their tag now names ------

_DRIFT_DEV = "registry:5000/kube-coder-dev:latest"
_DRIFT_PG = "registry:5000/postgres:16"
_DRIFT_MINIO = "registry:5000/minio:latest"


def _drift_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    tags: dict[str, str],
) -> tuple[TestClient, ControllerContext]:
    client, context, _registry = _drift_app(config, settings, metadata_store, tags)
    return client, context


def _drift_app(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    tags: dict[str, str],
) -> tuple[TestClient, ControllerContext, FakeRegistry]:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    resolving = config.model_copy(
        update={"digest_registries": [DigestRegistryConfig(host="registry:5000", plain_http=True)]}
    )
    registry = FakeRegistry(tags)
    context = make_context(
        resolving, settings, metadata_store, core_v1=FakeCoreV1(), registry=registry
    )
    return TestClient(create_app(context)), context, registry


def _container_row(name: str, image: str) -> dict[str, str]:
    return {"kind": "container", "name": name, "image": image}


def test_image_drift_names_the_containers_whose_tag_has_moved_on(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, context = _drift_client(
        config,
        settings,
        metadata_store,
        {_DRIFT_DEV: sample_digest("dev-now"), _DRIFT_PG: sample_digest("pg")},
    )
    context.cache.set_pod(
        "pvginkel-da-abc",
        LivePod(
            phase="Running",
            ready=True,
            pinned_images=frozenset(
                DigestPin(ImageCarrierKind.container, name, image, digest)
                for name, image, digest in (
                    ("dev", _DRIFT_DEV, sample_digest("dev-then")),
                    ("postgres", _DRIFT_PG, sample_digest("pg")),
                    ("minio", _DRIFT_MINIO, sample_digest("minio")),
                )
            ),
        ),
    )
    resp = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert resp.status_code == 200
    # minio's tag is not in the registry: no answer is no verdict.
    assert resp.json() == {
        "stale": [_container_row("dev", _DRIFT_DEV)],
        "unchecked": [_container_row("minio", _DRIFT_MINIO)],
    }


# Slice 253: the local-home ImageVolume, `.local`, is compared like a container. Each test composes
# the pod as a bring-up does — the facility references resolved against the registry, the pod
# composed at those digests and read back — so the route answers for what composition recorded.

_DRIFT_LOCAL_HOME = SAMPLE_CONFIG["images"]["localHome"]
_LOCAL_HOME_ROW = {"kind": "image-volume", "name": "home-local", "image": _DRIFT_LOCAL_HOME}


def _pod_composed_at_the_registrys_digests(context: ControllerContext) -> dict[str, Any]:
    """The pod of the minimal manifest, its facility images resolved against the registry and
    composed at the digests it answered."""
    manifest = Manifest.model_validate({"cwd": "DesignAssistant"})
    composer = PodComposer(
        context.config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    assert context.image_digests is not None
    images = context.image_digests.resolve("pvginkel-da-abc", composer.facility_images(manifest))
    composed = composer.compose(
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        "self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
        images=images,
    )
    return composed.pod


def test_image_drift_reports_the_local_home_volume_stale_once_its_tag_moves(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, context, registry = _drift_app(
        config,
        settings,
        metadata_store,
        {_DRIFT_DEV: sample_digest("dev"), _DRIFT_LOCAL_HOME: sample_digest("local-then")},
    )
    pod = _pod_composed_at_the_registrys_digests(context)
    context.cache.set_pod("pvginkel-da-abc", live_pod_from_obj(pod))
    fresh = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert fresh.status_code == 200
    # The dev image and the local-home image both answer at the digests composed.
    assert fresh.json() == {"stale": [], "unchecked": []}

    registry.tags[_DRIFT_LOCAL_HOME] = sample_digest("local-now")
    moved = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert moved.status_code == 200
    assert moved.json() == {"stale": [_LOCAL_HOME_ROW], "unchecked": []}


def test_image_drift_leaves_the_local_home_volume_unchecked_when_the_registry_does_not_answer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, context, registry = _drift_app(
        config,
        settings,
        metadata_store,
        {_DRIFT_DEV: sample_digest("dev"), _DRIFT_LOCAL_HOME: sample_digest("local-then")},
    )
    pod = _pod_composed_at_the_registrys_digests(context)
    context.cache.set_pod("pvginkel-da-abc", live_pod_from_obj(pod))
    registry.tags[_DRIFT_LOCAL_HOME] = sample_digest("local-now")
    registry.down = True
    resp = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert resp.status_code == 200
    # No answer is no verdict, for the volume as for the three containers on the dev image.
    assert resp.json() == {
        "stale": [],
        "unchecked": [
            _container_row("dev", _DRIFT_DEV),
            _container_row("home-seed", _DRIFT_DEV),
            _container_row("policy-render", _DRIFT_DEV),
            _LOCAL_HOME_ROW,
        ],
    }


def test_image_drift_of_a_pod_composed_before_the_volume_was_recorded_reports_its_containers(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, context, registry = _drift_app(
        config,
        settings,
        metadata_store,
        {_DRIFT_DEV: sample_digest("dev-then"), _DRIFT_LOCAL_HOME: sample_digest("local-then")},
    )
    pod = _pod_composed_at_the_registrys_digests(context)
    # Such a pod carries the containers' record alone.
    del pod["metadata"]["annotations"][CATALOG_IMAGE_VOLUMES_ANNOTATION]
    context.cache.set_pod("pvginkel-da-abc", live_pod_from_obj(pod))
    registry.tags[_DRIFT_DEV] = sample_digest("dev-now")
    registry.tags[_DRIFT_LOCAL_HOME] = sample_digest("local-now")
    resp = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {
        "stale": [
            _container_row("dev", _DRIFT_DEV),
            _container_row("home-seed", _DRIFT_DEV),
            _container_row("policy-render", _DRIFT_DEV),
        ],
        "unchecked": [],
    }


def test_image_drift_leaves_samba_out_however_its_tag_moves(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Samba's image is an app pin, composed as written: a tag that moved under it is no drift, and
    # one the registry no longer answers for is not unchecked either.
    client, context, registry = _drift_app(
        config.model_copy(update={"samba": SambaConfig.model_validate(SAMBA_CONFIG_BLOCK)}),
        settings,
        metadata_store,
        {
            _DRIFT_DEV: sample_digest("dev"),
            _DRIFT_LOCAL_HOME: sample_digest("local-then"),
            SAMBA_CONFIG_BLOCK["image"]: sample_digest("samba-then"),
        },
    )
    pod = _pod_composed_at_the_registrys_digests(context)
    assert "samba" in {c["name"] for c in pod["spec"]["initContainers"]}
    context.cache.set_pod("pvginkel-da-abc", live_pod_from_obj(pod))
    registry.tags[SAMBA_CONFIG_BLOCK["image"]] = sample_digest("samba-now")
    registry.tags[_DRIFT_LOCAL_HOME] = sample_digest("local-now")
    moved = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert moved.status_code == 200
    assert moved.json() == {"stale": [_LOCAL_HOME_ROW], "unchecked": []}

    registry.down = True
    unanswered = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert unanswered.status_code == 200
    assert "samba" not in {row["name"] for row in unanswered.json()["unchecked"]}


def test_image_drift_of_an_env_with_no_pod_is_empty(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _context = _drift_client(config, settings, metadata_store, {})
    resp = client.get("/environments/pvginkel-da-abc/image-drift", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {"stale": [], "unchecked": []}


def test_image_drift_of_an_unknown_environment_404(client: TestClient) -> None:
    resp = client.get("/environments/ghost/image-drift", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_filter_environments_by_status(client: TestClient) -> None:
    assert client.get("/environments?status=running", headers=AUTH).json()["items"]
    assert client.get("/environments?status=stopped", headers=AUTH).json()["items"] == []


def test_profiles(client: TestClient) -> None:
    resp = client.get("/profiles", headers=AUTH)
    assert resp.status_code == 200
    profile = resp.json()["items"][0]
    assert profile["name"] == "claude-dev"
    assert profile["defaultMemoryLimit"] == "8Gi"
    # The profile surface carries the name and the memory limit and nothing else: the value-free
    # capabilities listing went in slice 090, the tunnel default in slice 171.
    assert set(profile) == {"name", "defaultMemoryLimit"}


def test_capacity(client: TestClient) -> None:
    resp = client.get("/capacity", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["node"] == "srvk8s4"
    assert body["allocatableMemory"] == "64Gi"
    assert body["usedMemory"] == "2Gi"  # the default fake's whole-node sample
    assert body["committedMemory"] == "0"  # the env has no live pod in the fake cluster
    # slice 155 R3: the gate's own pair on the route. The fixture env is `running`, so it holds a
    # slot off the status term alone — the pod object the committed sum needs is what the fake
    # cluster lacks, and the two figures are read from different places.
    assert body["runningEnvironments"] == 1
    assert body["maxEnvironments"] == 2
    assert body["exemptEnvironments"] == 0  # slice 246: the fixture env sets no capacityExempt
    row = body["environments"][0]
    assert row["committedMemory"] == "8Gi"  # no pod → the profile limit as prospective size
    assert row["usedMemory"] is None


def test_an_install_that_names_no_node_runs_environments_up_to_the_default_cap(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A one-node cluster nobody labelled or named: the pod is bound to the controller's own node,
    # the next create is refused at the default cap, and the view names the same number.
    node = SimpleNamespace(metadata=SimpleNamespace(name="srvk8s4", labels={}), status=None)
    unnamed = {"placement": PlacementConfig(), "nodes": {}, "default_max_environments": 1}
    built = build_controller_app(
        metadata_store=metadata_store,
        config=config.model_copy(update=unnamed),
        settings=settings,
        core_v1=FakeCoreV1(nodes=[node]),
    )
    client = TestClient(built.app)

    assert (
        client.post("/environments", headers=AUTH, json={"repo": "pvginkel/A"}).status_code == 202
    )
    [pod] = built.core.pods_named.values()
    required = pod["spec"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert required["nodeSelectorTerms"] == [
        {"matchFields": [{"key": "metadata.name", "operator": "In", "values": ["srvk8s4"]}]}
    ]

    refused = client.post("/environments", headers=AUTH, json={"repo": "pvginkel/B"})
    assert refused.status_code == 409
    figures = ("node", "runningEnvironments", "maxEnvironments")
    assert [refused.json()[key] for key in figures] == ["srvk8s4", 1, 1]
    view = client.get("/capacity", headers=AUTH).json()
    assert [view[key] for key in figures] == ["srvk8s4", 1, 1]


def test_capacity_metrics_unavailable_still_answers_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R7/CT-07: the day-one state — the chart's RBAC grant is pushed but not deployed, so both
    # metrics tiers 403. Non-fatal: 200 with allocatable + committed intact, usage null.
    failure = _api_exception(403)
    built = build_controller_app(
        metadata_store=metadata_store,
        config=config,
        settings=settings,
        metrics_v1=FakeMetricsV1(node_error=failure, pod_error=failure),
    )
    resp = TestClient(built.app).get("/capacity", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["usedMemory"] is None
    assert body["allocatableMemory"] == "64Gi"
    assert body["committedMemory"] == "0"


def test_capacity_pod_spec_read_failure_fails_the_request(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-18: the live-pod-spec list is a core-apiserver read, not a metrics read — its failure
    # fails the request, visibly distinct from the metrics-unavailable 200 on the same route.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _api_exception(503)

    built.core.list_namespaced_pod = _boom
    resp = TestClient(built.app, raise_server_exceptions=False).get("/capacity", headers=AUTH)
    assert resp.status_code == 500


# --- slice 089: GET /catalog (read-only, unauthenticated) -------------------------------


def _catalog_config() -> ControllerConfig:
    """SAMPLE_CONFIG with per-service/toolchain `description`s and a `tcp/udp` port (D084) so the
    catalog payload exercises the description projection and the full port-type domain."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["description"] = "Postgres 16 relational database."
    config_dict["services"]["postgres"]["ports"] = [{"port": 5432, "type": "tcp/udp"}]
    config_dict["services"]["minio"]["description"] = "MinIO S3-compatible object store."
    config_dict["toolchains"]["esp-idf"]["description"] = "ESP-IDF firmware toolchain."
    return ControllerConfig.model_validate(config_dict)


def _catalog_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    core: FakeCoreV1 | None = None,
) -> tuple[TestClient, ControllerContext]:
    context = make_context(
        config, settings, metadata_store, core_v1=core if core is not None else FakeCoreV1()
    )
    return TestClient(create_app(context)), context


def test_catalog_is_open_with_no_bearer(settings: Settings, metadata_store: MetadataStore) -> None:
    # The route carries NO auth dependency: 200 with no Authorization header (mirrors tunnel/open).
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store)
    assert client.get("/catalog").status_code == 200


def test_catalog_is_open_even_with_invalid_token(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # An invalid bearer still 200s — the route ignores the header entirely (the assertion that stops
    # a later refactor from wrapping it in operator_only).
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store)
    resp = client.get("/catalog", headers={"Authorization": "Bearer not-the-real-token"})
    assert resp.status_code == 200


def test_catalog_payload_is_the_curated_config_read_in_config_order(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A service carries name/description/ports, its memory ceiling and its /work flag and NOTHING
    # else; a toolchain carries the first four plus its home overlays. Config-file order throughout;
    # a populated description flows config → endpoint (the controller half of CT-17); profiles are
    # names in config order; the top-level shape is exactly the four composite lists and the
    # deployment-wide secrets map.
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store)
    body = client.get("/catalog").json()

    assert set(body) == {"services", "toolchains", "secrets", "deploymentSecrets", "profiles"}
    assert [s["name"] for s in body["services"]] == ["postgres", "minio"]  # config order
    postgres, minio = body["services"]
    assert set(postgres) == {"name", "description", "ports", "memoryLimit", "mountWork"}
    assert postgres["description"] == "Postgres 16 relational database."
    assert postgres["ports"] == [{"port": 5432, "type": "tcp/udp"}]  # D084 tcp/udp domain
    assert minio["description"] == "MinIO S3-compatible object store."
    assert minio["ports"] == [{"port": 9000, "type": "http"}]

    assert [t["name"] for t in body["toolchains"]] == ["esp-idf"]
    toolchain = body["toolchains"][0]
    assert set(toolchain) == {"name", "description", "ports", "memoryLimit", "homeOverlays"}
    assert toolchain["description"] == "ESP-IDF firmware toolchain."
    assert toolchain["ports"] == [{"port": 8080, "type": "tcp"}]

    assert body["profiles"] == ["claude-dev"]  # names in config order


def test_catalog_toolchain_carries_its_memory_ceiling_and_home_overlays(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # R3: the two facts a session otherwise reads out of the sidecar's cgroup and
    # /proc/self/mountinfo. The ceiling is the TOOLCHAIN container's own limit (2Gi), never the dev
    # profile's (8Gi); a toolchain declaring no overlays still serves a present `[]`.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["description"] = "ESP-IDF firmware toolchain."
    config_dict["toolchains"]["go"] = {
        "container": {
            "image": "registry:5000/go:latest",
            "resources": {"limits": {"memory": "4Gi"}},
        },
        "description": "The Go toolchain.",
    }
    client, _ = _catalog_client(
        ControllerConfig.model_validate(config_dict), settings, metadata_store
    )

    esp, go = client.get("/catalog").json()["toolchains"]
    assert esp["memoryLimit"] == "2Gi"
    assert esp["homeOverlays"] == [".espressif"]
    assert go["memoryLimit"] == "4Gi"
    assert go["homeOverlays"] == []


def test_catalog_service_carries_its_memory_ceiling(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 252 (ruling D1): each service carries its sidecar's catalog limit — the default a
    # services `use:` entry's own `resources` lays over — read from the SERVICE container (postgres
    # 1Gi, minio 512Mi), never the dev profile's (8Gi); minio's explicit request does not stand in.
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store)

    postgres, minio = client.get("/catalog").json()["services"]
    assert postgres["memoryLimit"] == "1Gi"
    assert minio["memoryLimit"] == "512Mi"


def test_catalog_says_which_services_mount_work(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 246 (R4): each service says whether its sidecar mounts the env's /work — the catalog's
    # `mountWork`, false where the entry leaves it unset.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["mountWork"] = True
    client, _ = _catalog_client(
        ControllerConfig.model_validate(config_dict), settings, metadata_store
    )

    services = {s["name"]: s for s in client.get("/catalog").json()["services"]}
    assert services["minio"]["mountWork"] is True
    assert services["postgres"]["mountWork"] is False


def test_catalog_never_shows_a_service_its_declared_secrets(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # D182/D183: CatalogServiceView is name/description/ports/memoryLimit/mountWork, and slice 135's
    # `secrets` field does NOT join it — /catalog is unauthenticated, so neither the env-var names a
    # service needs nor the catalog keys behind them may leak through it.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["gitproxy"] = copy.deepcopy(SECRET_SERVICE_BLOCK)
    client, _ = _catalog_client(
        ControllerConfig.model_validate(config_dict), settings, metadata_store
    )

    body = client.get("/catalog").json()

    gitproxy = next(s for s in body["services"] if s["name"] == "gitproxy")
    assert set(gitproxy) == {"name", "description", "ports", "memoryLimit", "mountWork"}
    # Not just the key set: neither the env-var name nor the catalog key appears anywhere in the
    # services section. (`github-rw` DOES appear under `secrets` — that list is the live catalog's
    # own key set, which the route has always served.)
    services_json = json.dumps(body["services"])
    assert "GITHUB_TOKEN" not in services_json and "github-rw" not in services_json


def test_catalog_secrets_are_live_catalog_secret_keys(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `secrets` are the live catalog Secret's data KEYS (SecretCatalog.names(), keys-only per
    # D031) — make_context seeds SAMPLE_CATALOG_KEYS — served sorted for a stable payload.
    client, _ = _catalog_client(config, settings, metadata_store)
    body = client.get("/catalog").json()
    assert body["secrets"] == sorted(SAMPLE_CATALOG_KEYS)
    assert body["deploymentSecrets"] == {}  # the deployment declares no deployment-wide secret


def test_catalog_secrets_empty_and_200_on_catalog_unavailable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ruling A: when the catalog Secret is unreadable (SecretCatalog.names() raises
    # CatalogUnavailable) the `secrets` list is empty and the response is STILL 200 — /catalog never
    # returns an error status. The pure-config sections are unaffected.
    core = FakeCoreV1()
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store, core=core)
    core.secrets.pop(CATALOG_SECRET_NAME, None)  # the Secret is not there
    resp = client.get("/catalog")
    assert resp.status_code == 200
    body = resp.json()
    assert body["secrets"] == []
    assert [s["name"] for s in body["services"]] == ["postgres", "minio"]  # config reads unaffected


def test_catalog_secrets_empty_and_200_when_a_required_key_is_missing(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The second degradation branch of Ruling A, the read-OK-but-INCOMPLETE one: the catalog Secret
    # reads fine but omits a key the deployment declares for itself, which SecretCatalog.names()
    # raises CatalogUnavailable for exactly as it does for an unreadable Secret. `secrets` degrades
    # to empty and the response is still 200 — never a partial key list.
    #
    # Reaching this branch is what pins the route's `required_catalog_keys(context.config)`
    # argument: with an empty required set the seeded keys below are complete, and the four that
    # ARE present would be served.
    core = FakeCoreV1()
    seed_secret_catalog(core, [k for k in SAMPLE_CATALOG_KEYS if k != "kubeconfig"])
    client, _ = _catalog_client(_catalog_config(), settings, metadata_store, core=core)

    resp = client.get("/catalog")

    assert resp.status_code == 200
    body = resp.json()
    assert body["secrets"] == []
    assert [s["name"] for s in body["services"]] == ["postgres", "minio"]  # config reads unaffected


def _deployment_secrets_config() -> ControllerConfig:
    # Declared out of order, and `jenkins-token` under two variables (plan review r1 A1).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["secrets"] = {
        "OPENAI_API_KEY": "openai-api-key",
        "JENKINS_TOKEN": "jenkins-token",
        "JENKINS_API_TOKEN": "jenkins-token",
    }
    return ControllerConfig.model_validate(config_dict)


def test_catalog_marks_each_deployment_wide_secret_with_every_variable_it_arrives_as(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 232, ruling D2: `deploymentSecrets` inverts the deployment-wide map — each catalog key
    # to EVERY variable it arrives as, none dropped — sorted both ways, on the open route. The
    # `secrets` name list keeps its shape: the same sorted live keys.
    core = FakeCoreV1()
    seed_secret_catalog(core, [*SAMPLE_CATALOG_KEYS, "jenkins-token"])
    client, _ = _catalog_client(_deployment_secrets_config(), settings, metadata_store, core=core)

    body = client.get("/catalog").json()

    assert body["deploymentSecrets"] == {
        "jenkins-token": ["JENKINS_API_TOKEN", "JENKINS_TOKEN"],
        "openai-api-key": ["OPENAI_API_KEY"],
    }
    assert list(body["deploymentSecrets"]) == ["jenkins-token", "openai-api-key"]
    assert body["secrets"] == sorted([*SAMPLE_CATALOG_KEYS, "jenkins-token"])


@pytest.mark.parametrize("catalog_state", ["unreadable", "missing-a-deployment-wide-key"])
def test_catalog_deployment_secrets_empty_with_the_secret_names_on_an_unusable_catalog(
    catalog_state: str, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The marker degrades with the name list, so every key it holds is in `secrets`: an env
    # composed against an unusable catalog comes up on the recovery floor, which carries no
    # deployment-wide secret. A deployment-wide key the catalog lacks is the second branch (D1).
    core = FakeCoreV1()
    seed_secret_catalog(core)  # holds `openai-api-key` but not `jenkins-token`
    client, _ = _catalog_client(_deployment_secrets_config(), settings, metadata_store, core=core)
    if catalog_state == "unreadable":
        core.secrets.pop(CATALOG_SECRET_NAME)

    resp = client.get("/catalog")

    assert resp.status_code == 200
    assert resp.json()["secrets"] == []
    assert resp.json()["deploymentSecrets"] == {}


def test_repos_list_search_recent(client: TestClient) -> None:
    listing = client.get("/repos", headers=AUTH)
    assert listing.status_code == 200
    assert {r["repo"] for r in listing.json()["items"]} == {
        "pvginkel/DesignAssistant",
        "netide/Thing",
    }

    search = client.get("/repos?q=designassistant", headers=AUTH)
    items = search.json()["items"]
    assert items[0]["repo"] == "pvginkel/DesignAssistant"
    assert items[0]["distance"] == 0
    assert "netide/Thing" not in {r["repo"] for r in items}

    # An owner-token query matches via the namespace data token; a token absent from every
    # namespace and name matches nothing.
    owner = client.get("/repos?q=netide", headers=AUTH).json()["items"]
    assert {r["repo"] for r in owner} == {"netide/Thing"}
    assert client.get("/repos?q=nonexistent", headers=AUTH).json()["items"] == []

    assert client.get("/repos/recent", headers=AUTH).json()["items"] == []


def test_repos_github_outage_returns_502_github_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-03 / TS-CT-03-01: a total GitHub enumeration failure (GithubUnavailable) surfaces as a
    # 502 with the honest `github-unreachable` slug (distinct from `worker-unreachable`), the title
    # kept verbatim. ControllerContext is a mutable dataclass, so the repo_service is reassigned to
    # one backed by a fetcher that always raises.
    from kubecoder_controller.repos import GithubUnavailable, RepoService

    class _RaisingFetcher:
        async def fetch_all(self) -> list[RepoItem]:
            raise GithubUnavailable("all whitelisted namespaces failed to enumerate")

    client, context = _client_ctx(config, settings, metadata_store)
    context.repo_service = RepoService(_RaisingFetcher(), metadata_store)

    resp = client.get("/repos", headers=AUTH)
    assert resp.status_code == 502
    assert resp.headers["content-type"] == "application/problem+json"
    body = resp.json()
    assert body["type"] == "github-unreachable"
    assert body["title"] == "GitHub is unreachable"


def test_readyz_not_ready_without_watch(client: TestClient) -> None:
    resp = client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["checks"]["cacheSynced"] is False


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_readyz_503_when_watch_stale(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-03 through the HTTP layer: a stale watch flips /readyz to 503 with watchAlive false.
    from kubecoder_controller.watch import STALENESS_DEADLINE_SECONDS

    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    with parked_watch(context.watch):
        context.watch.start()
        app_client = TestClient(create_app(context))
        assert app_client.get("/readyz").status_code == 200  # fresh+alive → ready

        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        resp = app_client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json()["checks"]["watchAlive"] is False


# --- mutating routes (3b) --------------------------------------------------------------


def test_create_environment_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments", headers=AUTH, json={"repo": "pvginkel/NewThing"})
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "provisioning"
    env_id = body["envId"]
    assert resp.headers["location"] == f"/environments/{env_id}"
    assert "KubeCoder-Wait" not in resp.headers  # no wait asked, nothing to report
    # the async bring-up (inline in tests) applied the per-env objects
    assert env_id in context.k8s.core_v1.pods_named


def test_create_non_whitelisted_403(client: TestClient) -> None:
    resp = client.post("/environments", headers=AUTH, json={"repo": "stranger/Repo"})
    assert resp.status_code == 403
    assert resp.json()["type"] == "namespace-not-whitelisted"
    assert resp.headers["content-type"].startswith("application/problem+json")


def test_create_malformed_repo_422(client: TestClient) -> None:
    resp = client.post("/environments", headers=AUTH, json={"repo": "no-slash"})
    assert resp.status_code == 422
    assert resp.json()["type"] == "validation-error"


# --- the managing client (slice 250) -----------------------------------------------------

MCP_AUTH = {"Authorization": "Bearer mcp-test-token"}  # SAMPLE_CLIENT_TOKENS' `mcp` client


@pytest.mark.parametrize(("headers", "manager"), [(AUTH, "bot"), (MCP_AUTH, "mcp")])
def test_a_managed_create_records_the_client_the_bearer_names(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    headers: dict[str, str],
    manager: str,
) -> None:
    # V01 / V02: the same body from two clients records two managers — the bearer's, not the body's.
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post(
        "/environments", headers=headers, json={"repo": "pvginkel/NewThing", "managed": True}
    )
    assert resp.status_code == 202
    env_id = resp.json()["envId"]
    assert resp.json()["managedBy"] == manager
    assert context.metadata_store.read(env_id).managed_by == manager
    assert client.get(f"/environments/{env_id}", headers=AUTH).json()["managedBy"] == manager


@pytest.mark.parametrize(
    "body",
    [{"repo": "pvginkel/NewThing"}, {"repo": "pvginkel/NewThing", "managed": False}],
    ids=["omitted", "false"],
)
def test_an_unmanaged_create_records_no_manager(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, body: dict
) -> None:
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments", headers=AUTH, json=body)
    assert resp.status_code == 202
    assert resp.json()["managedBy"] is None
    assert context.metadata_store.read(resp.json()["envId"]).managed_by is None


@pytest.mark.parametrize("field", ["managedBy", "client"])
def test_no_body_field_can_name_the_manager(client: TestClient, field: str) -> None:
    # V02: the body has nothing that names a client, and a field that tries is refused before
    # anything is created.
    before = client.get("/environments", headers=AUTH).json()["items"]
    resp = client.post(
        "/environments",
        headers=AUTH,
        json={"repo": "pvginkel/NewThing", "managed": True, field: "pilot"},
    )
    _assert_validation_problem(resp)
    assert client.get("/environments", headers=AUTH).json()["items"] == before


def test_the_fleet_list_filters_on_the_manager_after_normalising_the_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V08: `managedBy` matches the client name exactly after the controller's normalisation
    # (strip + lower), combines with `status` and `repo`, and the unfiltered list keeps everything.
    write_env(metadata_store, "pvginkel-a-000001", "pvginkel/A", op=EnvOp.stop, managed_by="pilot")
    write_env(metadata_store, "pvginkel-b-000002", "pvginkel/B", managed_by="pilot")
    write_env(metadata_store, "pvginkel-a-000003", "pvginkel/A", op=EnvOp.stop)
    client, _context = _client_ctx(config, settings, metadata_store)

    def ids(query: str) -> set[str]:
        resp = client.get(f"/environments{query}", headers=AUTH)
        assert resp.status_code == 200
        return {env["envId"] for env in resp.json()["items"]}

    pilot = {"pvginkel-a-000001", "pvginkel-b-000002"}
    assert ids("") == pilot | {"pvginkel-a-000003"}
    assert ids("?managedBy=pilot") == pilot
    assert ids("?managedBy=%20Pilot%20") == pilot
    assert ids("?managedBy=pilot&status=stopped") == {"pvginkel-a-000001"}
    assert ids("?managedBy=pilot&repo=pvginkel/B") == {"pvginkel-b-000002"}
    assert ids("?managedBy=pilo") == set()


# --- a display name at create (slice 250) -------------------------------------------------


@pytest.mark.parametrize(
    ("sent", "stored"),
    [(" Pilot · Spike ", "Pilot · Spike"), (None, None), ("   ", None)],
    ids=["named", "null", "blank"],
)
def test_a_create_names_the_env_from_its_first_response(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    sent: str | None,
    stored: str | None,
) -> None:
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post(
        "/environments", headers=AUTH, json={"repo": "pvginkel/NewThing", "name": sent}
    )
    assert resp.status_code == 202
    assert resp.json()["name"] == stored
    assert context.metadata_store.read(resp.json()["envId"]).name == stored


@pytest.mark.parametrize(
    ("name", "status", "problem"),
    [
        ("x" * 65, 422, "validation-error"),
        ("tab\there", 422, "validation-error"),
        (" TAKEN ", 409, "name-conflict"),
        ("PVGINKEL-A-000002", 409, "name-conflict"),
    ],
)
def test_a_create_refused_on_its_name_creates_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    name: str,
    status: int,
    problem: str,
) -> None:
    write_env(metadata_store, "pvginkel-a-000001", "pvginkel/A", op=EnvOp.stop)
    metadata_store.set_name("pvginkel-a-000001", "taken")
    write_env(metadata_store, "pvginkel-a-000002", "pvginkel/A", op=EnvOp.stop)
    client, context = _client_ctx(config, settings, metadata_store)

    resp = client.post(
        "/environments", headers=AUTH, json={"repo": "pvginkel/NewThing", "name": name}
    )

    assert resp.status_code == status
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["type"] == problem
    assert sorted(context.metadata_store.list_env_ids()) == [
        "pvginkel-a-000001",
        "pvginkel-a-000002",
    ]


# --- CT-02: pydantic RequestValidationError → problem+json (TS-CT-02) -------------------


def _assert_validation_problem(resp: Any) -> None:
    # A pydantic body/query/path failure renders as problem+json (type=validation-error) with a
    # top-level `errors` extension of {loc, msg, type} dicts — and NO `input`/`ctx`/`url` leak.
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("application/problem+json")
    body = resp.json()
    assert body["type"] == "validation-error"
    errors = body["errors"]
    assert isinstance(errors, list) and errors
    for entry in errors:
        assert set(entry.keys()) == {"loc", "msg", "type"}


def test_validation_malformed_body_field_is_problem_json(client: TestClient) -> None:
    # TS-CT-02-01: a malformed body field ({"repo": ["x"]}, list where str) → problem+json.
    resp = client.post("/environments", headers=AUTH, json={"repo": ["x"]})
    _assert_validation_problem(resp)


def test_validation_bogus_enum_query_is_problem_json(client: TestClient) -> None:
    # TS-CT-02-04: a bogus enum QUERY param (?status=nonsense) → problem+json — proves the handler
    # covers query/path validation, not just the body.
    resp = client.get("/environments?status=nonsense", headers=AUTH)
    _assert_validation_problem(resp)


# --- an exception no handler maps → 500 `internal` problem+json -------------------------

# Shaped like the leak the fixed detail exists to prevent: an on-disk path in an exception's own
# text, which a `str(exc)` detail would put on an operator-facing surface.
LEAKY_FAULT = "catalog read failed: /var/lib/kubecoder/secrets/catalog"


def _unmapped_failure_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> TestClient:
    # The same seam test_capacity_pod_spec_read_failure_fails_the_request drives, raising a plain
    # exception no handler maps. `raise_server_exceptions=False` is what lets the body be read:
    # a handler registered for `Exception` sends its response and Starlette re-raises after it.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(LEAKY_FAULT)

    built.core.list_namespaced_pod = _boom
    return TestClient(built.app, raise_server_exceptions=False)


def test_unmapped_exception_is_internal_problem_json(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The plain-text `Internal Server Error` that broke every client's decode path is gone: the
    # body is byte-shaped like a mapped problem, down to the media type and the `type` slug.
    resp = _unmapped_failure_client(config, settings, metadata_store).get("/capacity", headers=AUTH)
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("application/problem+json")
    body = resp.json()
    assert body["type"] == "internal"
    assert body["status"] == 500
    assert body["title"] == INTERNAL_TITLE
    assert body["detail"] == INTERNAL_DETAIL


def test_unmapped_exception_never_puts_its_own_text_on_the_wire(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    resp = _unmapped_failure_client(config, settings, metadata_store).get("/capacity", headers=AUTH)
    assert LEAKY_FAULT not in resp.text
    assert "RuntimeError" not in resp.text


def test_unmapped_exception_logs_the_traceback(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The whole answer to "a polite 500 stops real bugs announcing themselves": the crash the wire
    # no longer carries is on the log, with its traceback and the request that produced it.
    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.errors"):
        resp = _unmapped_failure_client(config, settings, metadata_store).get(
            "/capacity", headers=AUTH
        )
    assert resp.status_code == 500
    records = [r for r in caplog.records if r.name == "kubecoder_controller.errors"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert str(records[0].exc_info[1]) == LEAKY_FAULT
    assert "/capacity" in records[0].getMessage()


def test_stop_environment_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    resp = client.post("/environments/pvginkel-da-abc/stop", headers=AUTH)
    assert resp.status_code == 202
    assert resp.json()["status"] == "stopping"
    assert ("pod", "pvginkel-da-abc") in context.k8s.core_v1.deleted


def test_stop_already_stopped_returns_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/stop", headers=AUTH)  # no pod → stopped
    assert resp.status_code == 200
    assert resp.json()["status"] == "stopped"


def test_kill_environment_force_deletes_and_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 051 (CT-04): a pod present → 202 (transitional stopping), force-deleted at the seam
    # (grace_period_seconds=0).
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    resp = client.post("/environments/pvginkel-da-abc/kill", headers=AUTH)
    assert resp.status_code == 202
    assert resp.json()["status"] == "stopping"
    assert ("pod", "pvginkel-da-abc") in context.k8s.core_v1.deleted
    assert context.k8s.core_v1.pod_delete_kwargs["pvginkel-da-abc"]["grace_period_seconds"] == 0


def test_kill_already_stopped_returns_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 051 (CT-03): a pod-less env → idempotent 200 no-op (stopped).
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/kill", headers=AUTH)  # no pod → stopped
    assert resp.status_code == 200
    assert resp.json()["status"] == "stopped"


def test_kill_while_deleting_returns_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 051 (CT-04): a kill must not fight a teardown — op=delete → 409 conflict.
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.delete,
        manifest=SAMPLE_MANIFEST,
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/kill", headers=AUTH)
    assert resp.status_code == 409
    assert resp.json()["type"] == "conflict"


def test_kill_unknown_returns_404(client: TestClient) -> None:
    # slice 051 (CT-04): an unknown env → 404 not-found.
    resp = client.post("/environments/ghost/kill", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_start_environment_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/start", headers=AUTH)
    assert resp.status_code == 202
    assert resp.json()["status"] == "starting"
    assert "pvginkel-da-abc" in context.k8s.core_v1.pods_named


# --- the ① wait (slice 216) ------------------------------------------------------------
# The predicate, the anchor and what an expiry answers are proved a layer down in test_env_wait.py;
# these are the route-level facts: which routes carry the two query arguments, that a held call is
# actually held, and that the answer is the POST-wait snapshot under each route's own status rule.
# A held request runs in the TestClient's own loop thread, so the test body drives the bring-up (and
# the watch's publish) from outside it — the production arrangement, where the reconciler publishes
# from a watch thread and wakes the waiter across it.


# The worker's terminal advisory-setup report: what a settled env's projection carries, and what
# `setupRunning: false` alone does not distinguish from "the worker has not been heard from".
_SETTLED_SETUP = {
    "overall": "succeeded",
    "steps": [{"name": "apt-update", "command": "apt-get update", "status": "succeeded"}],
}


def _wait_attached(context: ControllerContext) -> None:
    """Block until the held call has subscribed — its attach runs off the loop, so a test that
    published before it landed would be publishing to nobody."""
    for _ in range(400):
        if context.env_state_hub._subs:
            return
        time.sleep(0.005)
    raise AssertionError("the held call never attached")


def _publish_pod_ready(context: ControllerContext, env_id: str) -> None:
    """What the pod watch does for a real env: the pod is Ready, so the reconciler's projection goes
    out. No watch runs in the suite, so the two halves are driven here."""
    context.cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = context.store.get(env_id)
    assert env is not None
    context.env_state_hub.publish(env_id, env)


def test_start_with_a_wait_holds_until_the_environment_is_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole point of the wait: the caller stops watching pod readiness from outside the API.
    # DeferredExecutor is the production shape — the bring-up is queued, not run inside submit.
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    executor = DeferredExecutor()
    context = make_context(config, settings, metadata_store, executor=executor)
    client = TestClient(create_app(context))

    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(
            client.post,
            "/environments/pvginkel-da-abc/start?wait=ready&waitMs=30000",
            headers=AUTH,
        )
        _wait_attached(context)
        assert not held.done()  # queued bring-up: the env reads `starting`
        executor.run_pending()
        assert not held.done()  # applied, but no pod has gone Ready yet
        _publish_pod_ready(context, "pvginkel-da-abc")
        resp = held.result(timeout=10)

    # start's own 200/202 rule, read over the POST-wait snapshot.
    assert resp.status_code == 200
    assert resp.json()["status"] == "running"
    assert resp.headers["KubeCoder-Wait"] == "answered"


def _restartable_running_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, ControllerContext, FakeCoreV1, DeferredExecutor]:
    """A running, settled env whose restart queues its bring-up on a DeferredExecutor — so the
    pre-bring-up snapshot (still `running`, the old pod only being deleted) is what the call holds
    until the test runs the job, or never, when it does not."""
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    core = FakeCoreV1()
    pod, service = _running_pod_service(SAMPLE_MANIFEST)
    core.pods_named["pvginkel-da-abc"] = pod
    if service is not None:
        core.services_named["pvginkel-da-abc"] = service
    executor = DeferredExecutor()
    context = make_context(config, settings, metadata_store, core_v1=core, executor=executor)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    seed_worker_status(
        context.worker_status_cache, "pvginkel-da-abc", setup=_SETTLED_SETUP, setup_final=True
    )
    return TestClient(create_app(context)), context, core, executor


def test_restart_with_a_wait_is_not_answered_by_the_pre_bring_up_snapshot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # restart answers start's PRE-bring-up snapshot, which reads `running` with `setupRunning`
    # false — both predicates — because the old pod is only being deleted. An unanchored wait would
    # return at t=0 and hand the caller the 409 conflict it waited to avoid. Here the projection
    # never changes across the bring-up (the cached pod stays Ready), so the ONLY thing that can
    # answer this call is the gate's own settle wake.
    client, context, core, executor = _restartable_running_env(config, settings, metadata_store)

    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(
            client.post,
            "/environments/pvginkel-da-abc/restart?wait=settled&waitMs=30000",
            headers=AUTH,
        )
        _wait_attached(context)
        time.sleep(0.05)
        assert not held.done()
        executor.run_pending()
        resp = held.result(timeout=10)

    assert resp.status_code == 202
    assert resp.json()["status"] == "running"
    assert resp.headers["KubeCoder-Wait"] == "answered"
    assert ("pod", "pvginkel-da-abc") in core.deleted


def test_a_restart_whose_wait_expires_before_its_bring_up_says_it_was_not_answered(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The case the body alone cannot tell apart from an answered wait: the pre-bring-up snapshot
    # reads `running` with setup over. The bring-up never runs inside this budget.
    client, _context, _core, _executor = _restartable_running_env(config, settings, metadata_store)

    resp = client.post("/environments/pvginkel-da-abc/restart?wait=settled&waitMs=50", headers=AUTH)

    assert resp.status_code == 202
    assert resp.json()["status"] == "running"
    assert resp.headers["KubeCoder-Wait"] == "not-answered"


def test_an_op_route_without_a_wait_writes_no_wait_header(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Absent `wait`, the route answers exactly as it did before the header existed.
    client, _context, _core, _executor = _restartable_running_env(config, settings, metadata_store)

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 202
    assert "KubeCoder-Wait" not in resp.headers


def test_a_held_create_whose_bring_up_has_not_run_says_it_was_not_answered(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    context = make_context(
        config, settings, metadata_store, core_v1=FakeCoreV1(), executor=DeferredExecutor()
    )
    client = TestClient(create_app(context))

    resp = client.post(
        "/environments?wait=ready&waitMs=50", headers=AUTH, json={"repo": "pvginkel/NewThing"}
    )

    assert resp.status_code == 202
    assert resp.headers["location"] == f"/environments/{resp.json()['envId']}"
    assert resp.headers["KubeCoder-Wait"] == "not-answered"


def test_a_held_reset_whose_bring_up_has_not_run_says_it_was_not_answered(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    context = make_context(config, settings, metadata_store, executor=DeferredExecutor())
    client = TestClient(create_app(context))

    resp = client.post("/environments/pvginkel-da-abc/reset?wait=ready&waitMs=50", headers=AUTH)

    assert resp.status_code == 202
    assert resp.headers["KubeCoder-Wait"] == "not-answered"


def test_settled_is_not_answered_before_the_workers_setup_is_known(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A bring-up's first `running` projection carries `setupRunning: false` structurally — the pod
    # is Ready (advisory setup never gates readiness) and no worker status has been pulled yet, so
    # the flag's presence gate answers false. `settled` must not answer from it: a driver that
    # waited would start a session against an env whose setup sequence has not begun reporting.
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    executor = DeferredExecutor()
    context = make_context(config, settings, metadata_store, executor=executor)
    client = TestClient(create_app(context))

    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(
            client.post,
            "/environments/pvginkel-da-abc/start?wait=settled&waitMs=30000",
            headers=AUTH,
        )
        _wait_attached(context)
        executor.run_pending()
        _publish_pod_ready(context, "pvginkel-da-abc")
        time.sleep(0.05)
        assert not held.done()  # running, and the worker has said nothing about its setup
        seed_worker_status(
            context.worker_status_cache,
            "pvginkel-da-abc",
            setup=_SETTLED_SETUP,
            setup_final=True,
        )
        _publish_pod_ready(context, "pvginkel-da-abc")
        resp = held.result(timeout=10)

    assert resp.status_code == 200
    assert resp.json()["setupRunning"] is False
    assert resp.json()["setup"]["overall"] == "succeeded"


def test_get_with_a_wait_answers_at_once_when_the_environment_is_there(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `get` scheduled no bring-up, so it reads the predicate directly.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    seed_worker_status(
        context.worker_status_cache, "pvginkel-da-abc", setup=_SETTLED_SETUP, setup_final=True
    )

    resp = client.get("/environments/pvginkel-da-abc?wait=settled", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json()["status"] == "running"
    assert "KubeCoder-Wait" not in resp.headers  # the report is the four op routes' alone


def test_a_held_get_of_an_env_in_use_answers_its_last_activity_as_of_the_reply(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A held read answers the hub's frame, and the reconciler leaves an in-use env's frame at the
    # instant it was handed over for as long as nothing else about the env moves. Published here by
    # hand, as the reconciler would have hours ago.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    seed_worker_status(context.worker_status_cache, "pvginkel-da-abc", in_use=True)
    handed = context.store.get("pvginkel-da-abc")
    assert handed is not None
    hours_ago = datetime(2026, 10, 8, 9, 0, tzinfo=UTC)
    context.env_state_hub.publish(
        "pvginkel-da-abc", handed.model_copy(update={"last_env_activity": hours_ago})
    )
    before = datetime.now(UTC)

    resp = client.get("/environments/pvginkel-da-abc?wait=ready", headers=AUTH)

    assert resp.status_code == 200
    assert datetime.fromisoformat(resp.json()["lastEnvActivity"]) >= before


def test_an_expired_wait_answers_the_snapshot_with_the_predicate_unmet(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An expiry is an ANSWER — the caller re-polls, it does not enter a failure path. The env is
    # running with its setup sequence still going, so `settled` is never reached inside the budget.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    seed_worker_status(context.worker_status_cache, "pvginkel-da-abc", setup_final=False)

    resp = client.get("/environments/pvginkel-da-abc?wait=settled&waitMs=50", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json()["setupRunning"] is True


def test_an_unknown_wait_level_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.get("/environments/pvginkel-da-abc?wait=eventually", headers=AUTH)
    assert resp.status_code == 422
    assert resp.json()["type"] == "validation-error"


def test_delete_environment_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.delete("/environments/pvginkel-da-abc", headers=AUTH)
    assert resp.status_code == 202
    assert resp.json()["status"] == "deleting"
    core_kinds = {kind for kind, _ in context.k8s.core_v1.deleted}
    assert core_kinds == {"pod", "service", "secret", "config_map"}


def test_delete_unknown_returns_404(client: TestClient) -> None:
    resp = client.delete("/environments/ghost", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_reset_environment_returns_202(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-01 (CT-09): a stopped env (op=stop, no pod in cache) → 202, Environment in starting,
    # the pod recreated (inline bring-up against the wiped work/).
    write_env(
        metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
    )
    client, context = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/reset", headers=AUTH)
    assert resp.status_code == 202
    assert resp.json()["status"] == "starting"
    assert "pvginkel-da-abc" in context.k8s.core_v1.pods_named


def test_reset_running_is_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-02 (CT-09): a running env → 409 conflict (problem+json, type conflict).
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    resp = client.post("/environments/pvginkel-da-abc/reset", headers=AUTH)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"


def test_reset_unknown_is_404(client: TestClient) -> None:
    # TS-05-03 (CT-09): an unknown env → 404 not-found.
    resp = client.post("/environments/ghost/reset", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_reset_requires_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-04 (CT-09): no bearer → 401.
    client, _ = _client_ctx(config, settings, metadata_store)
    assert client.post("/environments/pvginkel-da-abc/reset").status_code == 401


def test_tunnel_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning
    resp = client.post("/environments/pvginkel-da-abc/tunnel", headers=AUTH)
    assert resp.status_code == 409


def test_session_routes_are_wired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning
    for resp in (
        client.get("/environments/pvginkel-da-abc/sessions", headers=AUTH),
        client.post("/environments/pvginkel-da-abc/sessions", headers=AUTH),
        client.delete("/environments/pvginkel-da-abc/sessions/claude", headers=AUTH),
    ):
        assert resp.status_code == 409
        assert resp.json()["type"] == "conflict"


def test_session_cwds_route_is_outside_the_proxy_gate(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The controller answers the launch-folder list itself, off the share: an env that is not
    # running answers 200 with its folders — the `cwds` key present even when empty — and an
    # unknown one 404.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning
    url = "/environments/pvginkel-da-abc/sessions/cwds"

    assert client.get(url, headers=AUTH).json() == {"cwds": [], "configuredCwd": "DesignAssistant"}

    checkout = metadata_store.env_dir("pvginkel-da-abc") / "work" / "DesignAssistant"
    git_checkout(checkout, commit=["CLAUDE.md", "docs/CLAUDE.md"])
    resp = client.get(url, headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {
        "cwds": ["DesignAssistant", "DesignAssistant/docs"],
        "configuredCwd": "DesignAssistant",
    }

    unknown = client.get("/environments/pvginkel-zz-000000/sessions/cwds", headers=AUTH)
    assert unknown.status_code == 404 and unknown.json()["type"] == "not-found"


def test_headless_drive_routes_are_wired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The new headless drive routes reach the service (env not running → 409 conflict), proving
    # they are mounted and env-gated. The response GET resolves BEFORE streaming, so a pre-stream
    # failure is a clean 409 problem+json, never a 200 empty SSE.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning
    base = "/environments/pvginkel-da-abc/sessions"
    for resp in (
        client.post(f"{base}/headless", headers=AUTH),
        client.post(f"{base}/headless/claude/messages", headers=AUTH, json={"message": "hi"}),
        client.get(f"{base}/headless/claude/response", headers=AUTH),
        client.get(f"{base}/headless/claude/log", headers=AUTH),
        client.post(f"{base}/headless/claude/interrupt", headers=AUTH),
        client.get(f"{base}/claude", headers=AUTH),
    ):
        assert resp.status_code == 409
        assert resp.json()["type"] == "conflict"


def test_send_message_requires_body(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The send body (HeadlessSendRequest) is required — a body-less POST is a validation-error
    # problem+json, distinct from the create-headless POST whose body is optional.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post(
        "/environments/pvginkel-da-abc/sessions/headless/claude/messages", headers=AUTH
    )
    _assert_validation_problem(resp)


_RESPONSE_ROUTE = "/environments/pvginkel-da-abc/sessions/headless/claude/response"


def _response_route_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    sse: bytes,
    requests: list[httpx.Request],
) -> TestClient:
    """A running env whose worker answers the response stream with ``sse``, recording each
    request the controller makes of it in ``requests``."""
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7")
    )
    built.core.secrets[f"{env_id}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )

    async def sse_stream() -> object:
        # A genuinely-streaming body (not eager content), so aiter_raw() streams it through as
        # the real un-consumed worker stream would.
        yield sse

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse_stream()
        )

    built.context.session_service._response_stream = open_response_stream(
        httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return TestClient(built.app)


def test_headless_response_route_streams_worker_sse_through(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level: a running env with an injected mock worker SSE → the ①
    # response endpoint returns a text/event-stream StreamingResponse whose body is the worker's
    # frames verbatim (surface ①'s one passthrough stream, CT-30).
    sse = (
        b'event: log\ndata: {"line":"working","offset":9}\n\n'
        b'event: result\ndata: {"turn":1,"result":"done"}\n\n'
    )
    requests: list[httpx.Request] = []
    client = _response_route_client(config, settings, metadata_store, sse, requests)

    resp = client.get(_RESPONSE_ROUTE, headers=AUTH)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.content == sse
    # No `format` asked, none forwarded: the worker streams its default, the condensed frames.
    assert [dict(r.url.params) for r in requests] == [{}]


def test_headless_response_route_forwards_raw_format_and_streams_raw_frames_through(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `format=raw` reaches the worker beside `waitMs` and `offset`, and its frames — claude's own
    # lines with their `id:` reconnect offsets — come back byte for byte.
    sse = (
        b'event: raw\nid: 61\ndata: {"type":"system","subtype":"init","session_id":"s"}\n\n'
        b'event: raw\nid: 140\ndata: {"type":"stream_event","event":{"type":"message_start"}}\n\n'
        b'event: result\ndata: {"turn":1,"result":"done"}\n\n'
    )
    requests: list[httpx.Request] = []
    client = _response_route_client(config, settings, metadata_store, sse, requests)

    resp = client.get(
        _RESPONSE_ROUTE, headers=AUTH, params={"format": "raw", "waitMs": 5000, "offset": 61}
    )

    assert resp.status_code == 200
    assert resp.content == sse
    assert [dict(r.url.params) for r in requests] == [
        {"waitMs": "5000", "offset": "61", "format": "raw"}
    ]


@pytest.mark.parametrize(
    ("value", "forwarded"),
    [("condensed", {"format": "condensed"}), ("", {})],
)
def test_headless_response_route_forwards_the_default_format(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    value: str,
    forwarded: dict[str, str],
) -> None:
    # `condensed` is forwarded as asked; an empty `format` is the worker's default, as absent.
    sse = b'event: result\ndata: {"turn":1,"result":"done"}\n\n'
    requests: list[httpx.Request] = []
    client = _response_route_client(config, settings, metadata_store, sse, requests)

    resp = client.get(_RESPONSE_ROUTE, headers=AUTH, params={"format": value})

    assert resp.status_code == 200
    assert resp.content == sse
    assert [dict(r.url.params) for r in requests] == [forwarded]


@pytest.mark.parametrize("value", ["json", "RAW", " raw"])
def test_headless_response_route_refuses_an_unknown_format_before_the_worker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, value: str
) -> None:
    requests: list[httpx.Request] = []
    client = _response_route_client(config, settings, metadata_store, b"", requests)

    resp = client.get(_RESPONSE_ROUTE, headers=AUTH, params={"format": value})

    _assert_validation_problem(resp)
    assert requests == []


_HEADLESS_ROUTE = "/environments/pvginkel-da-abc/sessions/headless"
_NO_PROFILE_TITLE = (
    "sandboxing is not enabled for this environment: its pod was composed without "
    "controllerConfig.sandboxAppArmorProfile"
)


def _headless_worker_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    worker: httpx.Response,
    requests: list[httpx.Request],
) -> TestClient:
    """A running env whose session service talks to a mock worker answering every call with
    ``worker``, each request it receives recorded in ``requests``."""
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7")
    )
    built.core.secrets[f"{env_id}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return worker

    built.context.session_service._worker = WorkerClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return TestClient(built.app)


def _worker_problem(status: int, type_: str, title: str) -> httpx.Response:
    # The worker's own problem.Write shape: no detail on any of its create refusals.
    return httpx.Response(
        status,
        headers={"content-type": "application/problem+json"},
        json={"type": type_, "title": title, "status": status},
    )


def test_headless_create_route_forwards_the_sandbox_knobs(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    requests: list[httpx.Request] = []
    snapshot = {
        "name": "claude",
        "title": "claude",
        "mode": "headless",
        "cwd": "/work/DesignAssistant",
        "lastActivityAt": "2026-10-20T08:00:00Z",
        "status": "starting",
    }
    client = _headless_worker_client(
        config, settings, metadata_store, httpx.Response(200, json=snapshot), requests
    )
    body = {
        "sandbox": True,
        "sandboxWritableDirs": ["/work/DesignAssistant/out", "/work/scratch"],
        "sandboxReadOnlyCwd": True,
        "disableFleetAdmin": True,
    }

    resp = client.post(_HEADLESS_ROUTE, headers=AUTH, json=body)

    assert resp.status_code == 200
    assert resp.json()["name"] == "claude"
    sent = json.loads(requests[0].content)
    assert {key: sent[key] for key in body} == body


@pytest.mark.parametrize(
    ("worker", "status", "type_"),
    [
        (
            _worker_problem(409, "capability-unavailable", _NO_PROFILE_TITLE),
            409,
            "capability-unavailable",
        ),
        (
            _worker_problem(
                400,
                "validation-error",
                'invalid sandbox scope: sandboxWritableDirs entry "/work/gone" does not exist',
            ),
            422,
            "validation-error",
        ),
        (
            _worker_problem(
                400,
                "validation-error",
                "invalid sandbox scope: the read-only cwd /work/DesignAssistant is also a "
                "writable root, /work/DesignAssistant",
            ),
            422,
            "validation-error",
        ),
        (
            _worker_problem(
                400,
                "validation-error",
                'invalid env "KUBECODER_X=1": NAME must not begin with KUBECODER_ '
                "(reserved for the environment's own variables)",
            ),
            422,
            "validation-error",
        ),
    ],
    ids=["no-profile", "writable-dir-missing", "ro-cwd-is-writable-root", "reserved-env-name"],
)
def test_headless_create_route_relays_the_workers_refusal(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    worker: httpx.Response,
    status: int,
    type_: str,
) -> None:
    # The worker's refusal reaches the ① caller with its type and its title — the cause, naming
    # the path or the missing configuration — where every other worker status is mapped. The
    # worker's 400 answers as 422: ① has no 400.
    requests: list[httpx.Request] = []
    client = _headless_worker_client(config, settings, metadata_store, worker, requests)

    resp = client.post(_HEADLESS_ROUTE, headers=AUTH, json={"sandbox": True})

    assert resp.status_code == status
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json() == {"type": type_, "title": worker.json()["title"], "status": status}
    assert len(requests) == 1


def test_headless_create_route_still_maps_a_worker_500_to_internal(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    requests: list[httpx.Request] = []
    worker = _worker_problem(500, "internal", "failed to create headless session")
    client = _headless_worker_client(config, settings, metadata_store, worker, requests)

    resp = client.post(_HEADLESS_ROUTE, headers=AUTH)

    assert resp.status_code == 500
    assert resp.json()["type"] == "internal"
    assert resp.json()["title"] == "the session request failed inside the environment"


@pytest.mark.parametrize(
    ("worker", "status", "type_"),
    [
        (_worker_problem(400, "validation-error", "bad request"), 500, "internal"),
        (_worker_problem(409, "session-busy", "busy"), 409, "session-busy"),
    ],
    ids=["400", "409"],
)
def test_headless_send_route_keeps_its_worker_mapping(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    worker: httpx.Response,
    status: int,
    type_: str,
) -> None:
    # The relay is the create's alone: the send maps a worker 400 to 500 and a 409 to
    # session-busy, its titles the controller's own.
    requests: list[httpx.Request] = []
    client = _headless_worker_client(config, settings, metadata_store, worker, requests)

    resp = client.post(f"{_HEADLESS_ROUTE}/claude/messages", headers=AUTH, json={"message": "hi"})

    assert resp.status_code == status
    assert resp.json()["type"] == type_
    assert resp.json()["title"] != worker.json()["title"]


@pytest.mark.parametrize(
    ("body", "mid_turn"),
    [
        ({"message": "hi", "midTurn": True}, True),
        ({"message": "hi", "midTurn": False}, False),
        ({"message": "hi"}, False),
    ],
    ids=["opted-in", "plain", "absent"],
)
def test_headless_send_route_forwards_the_mid_turn_opt_in(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    body: dict[str, object],
    mid_turn: bool,
) -> None:
    # The send's opt-in reaches the worker's body; an absent one is the plain send.
    requests: list[httpx.Request] = []
    client = _headless_worker_client(
        config, settings, metadata_store, httpx.Response(202), requests
    )

    resp = client.post(f"{_HEADLESS_ROUTE}/claude/messages", headers=AUTH, json=body)

    assert resp.status_code == 202
    assert requests[0].url.path == "/sessions/headless/claude/messages"
    assert json.loads(requests[0].content) == {"message": "hi", "midTurn": mid_turn}


def test_headless_send_route_passes_an_opted_in_send_s_409_through(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A worker that refuses an opted-in send (its turn is ending or being interrupted) answers the
    # same session-busy the plain send's refusal does.
    requests: list[httpx.Request] = []
    worker = _worker_problem(409, "session-busy", "session is busy with an in-flight turn")
    client = _headless_worker_client(config, settings, metadata_store, worker, requests)

    resp = client.post(
        f"{_HEADLESS_ROUTE}/claude/messages", headers=AUTH, json={"message": "hi", "midTurn": True}
    )

    assert resp.status_code == 409
    assert resp.json()["type"] == "session-busy"
    assert json.loads(requests[0].content)["midTurn"] is True


def test_state_stream_pushes_the_snapshot_then_the_next_projection(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level (slice 164): the pushed-state stream answers with the env's
    # whole state on connect and again on the next projection the hub is handed — the second frame
    # is a full Environment, not a poke and not a delta.
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def bring_the_env_up(_index: int) -> None:
        # Exactly what the reconciler hands the hub when the pod lands: the re-derived projection.
        built.context.cache.set_pod(
            env_id,
            LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7"),
        )
        env = built.context.store.get(env_id)
        assert env is not None
        built.context.env_state_hub.publish(env_id, env)

    status, headers, frames = asyncio.run(
        drive_sse(
            built.app,
            f"/environments/{env_id}/state",
            headers=AUTH,
            want=2,
            on_frame=bring_the_env_up,
        )
    )

    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    snapshot, change = (json.loads(f.removeprefix(b"data: ")) for f in frames)
    assert (snapshot["envId"], snapshot["status"]) == (env_id, "provisioning")
    assert (change["envId"], change["status"]) == (env_id, "running")
    assert change["repo"] == "pvginkel/DesignAssistant"
    # The window departed (http.disconnect), so the hub holds nothing for it.
    assert built.context.env_state_hub._subs == {}


def test_state_stream_unknown_env_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An env the controller cannot project is a problem+json 404, never a 200 with an empty stream.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    status, headers, frames = asyncio.run(
        drive_sse(built.app, "/environments/ghost-000000/state", headers=AUTH)
    )
    assert status == 404
    assert headers["content-type"].startswith("application/problem+json")
    assert json.loads(frames[0])["type"] == "not-found"
    assert built.context.env_state_hub._subs == {}


def test_state_stream_of_an_unreadable_record_is_a_retryable_fault_not_a_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stream route made the collapse the single-env GET no longer makes: the hub's connect
    # snapshot is `store.get`, whose `None` is absence AND a faulted read alike, so a record still
    # on the share answered "no such env" to the one client that holds the env's whole state path.
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    path = metadata_store.metadata_path(env_id)
    path.chmod(0o000)
    try:
        status, headers, frames = asyncio.run(
            drive_sse(built.app, f"/environments/{env_id}/state", headers=AUTH)
        )
    finally:
        path.chmod(0o600)

    assert status == 503
    assert headers["content-type"].startswith("application/problem+json")
    body = json.loads(frames[0])
    assert body["type"] == "environment-unreadable"
    assert env_id in body["title"]
    # Refused before a byte of the stream: nothing stays registered with the hub.
    assert built.context.env_state_hub._subs == {}
    # Retryable, and the fault was one-shot: the next connect carries the snapshot.
    status, headers, _frames = asyncio.run(
        drive_sse(built.app, f"/environments/{env_id}/state", headers=AUTH)
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")


def _past_the_usage_seed(frames: list[bytes]) -> list[bytes]:
    """A composed-root ``/stream`` connect's frames after its first, which is the usage channel's
    connect seed (slice 251)."""
    assert frames[0].startswith(b"event: usage\ndata: ")
    return frames[1:]


def test_the_fleet_stream_carries_every_env_and_says_when_one_is_gone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level (slice 182): one subscription, no snapshot on connect, a state
    # frame per env whose projection moved and a `gone` frame when one departs.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    write_env(metadata_store, "netide-thing-def", "netide/Thing", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def publish_both(_index: int | None = None) -> None:
        for env_id in ("pvginkel-da-abc", "netide-thing-def"):
            env = built.context.store.get(env_id)
            assert env is not None
            built.context.fleet_stream_hub.publish(env_id, env)

    def delete_the_second(index: int) -> None:
        if index == 3:
            built.context.fleet_stream_hub.forget("netide-thing-def")

    status, headers, frames = asyncio.run(
        drive_sse(
            built.app,
            "/stream",
            headers=AUTH,
            want=4,
            on_open=publish_both,
            on_frame=delete_the_second,
        )
    )

    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    first, second, gone = _past_the_usage_seed(frames)
    assert first.startswith(b"event: state\ndata: ")
    assert json.loads(first.removeprefix(b"event: state\ndata: "))["envId"] == "pvginkel-da-abc"
    assert json.loads(second.removeprefix(b"event: state\ndata: "))["envId"] == "netide-thing-def"
    assert gone == b'event: gone\ndata: {"envId":"netide-thing-def"}\n\n'
    # The client departed (http.disconnect), so the hub holds nothing for it.
    assert built.context.fleet_stream_hub._subs == set()


def test_the_fleet_stream_seeds_a_connecting_client_with_every_envs_session_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level (slice 189): unlike the state channel this one IS seeded on
    # connect — there is no fleet-wide session route for a client to reconcile against — so a
    # subscriber that has just attached knows every env's set before anything moves.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    write_env(metadata_store, "netide-thing-def", "netide/Thing", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.fleet_stream_hub.publish_sessions(
        "pvginkel-da-abc", [session_view("claude", title="Reviewing the chart")]
    )
    built.context.fleet_stream_hub.publish_sessions("netide-thing-def", [])

    status, _headers, frames = asyncio.run(drive_sse(built.app, "/stream", headers=AUTH, want=3))

    assert status == 200
    seeded = {}
    for frame in _past_the_usage_seed(frames):
        assert frame.startswith(b"event: sessions\ndata: ")
        payload = json.loads(frame.removeprefix(b"event: sessions\ndata: "))
        seeded[payload["envId"]] = [s["title"] for s in payload["sessions"]]
    assert seeded == {"pvginkel-da-abc": ["Reviewing the chart"], "netide-thing-def": []}


def test_the_fleet_stream_resumes_notifications_at_the_clients_own_position(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 182 at the route level: the notification channel rides the same subscription, and the
    # position is keyed by the client the CREDENTIAL resolved to — the request carries nothing that
    # claims it. What was emitted while that client was away is delivered when it comes back.
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def notify() -> None:
        built.context.fleet_stream_hub.publish_notification(env_id, "hello <b>op</b>")

    status, _headers, frames = asyncio.run(
        drive_sse(built.app, "/stream", headers=AUTH, want=2, on_open=notify)
    )
    assert status == 200
    head, _, payload = _past_the_usage_seed(frames)[0].partition(b"\ndata: ")
    assert head == b"event: notification\nid: 1"
    assert json.loads(payload) == {"envId": env_id, "message": "hello <b>op</b>"}

    # Emitted with nobody attached — the log holds it, and the reconnect is handed it.
    built.context.fleet_stream_hub.publish_notification(env_id, "while away")
    status, _headers, frames = asyncio.run(drive_sse(built.app, "/stream", headers=AUTH, want=2))
    assert status == 200
    note = _past_the_usage_seed(frames)[0]
    assert json.loads(note.partition(b"\ndata: ")[2])["message"] == "while away"

    # The position lives on the share under the client's name (`test-token` is the `bot` client),
    # so the next connect is owed nothing and no other client inherited the reads.
    cursors = NotificationCursorStore(metadata_store.root)
    assert cursors.read("bot") == 2
    assert cursors.read("mcp") is None


def test_a_rename_reaches_the_state_stream_as_it_lands(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 173, R2: the rename route drives its own reconcile, so a window holding the stream is
    # shown the new display name as the rename lands — not on the next unrelated reconcile and not
    # on the watch's ~300 s resync. Driven through the wired composition root (the route's own
    # off-thread phase), which is where the reconcile is hung.
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def rename_the_env(_index: int) -> None:
        built.context.rename_service.validate_and_persist(env_id, "the new name")

    status, _headers, frames = asyncio.run(
        drive_sse(
            built.app,
            f"/environments/{env_id}/state",
            headers=AUTH,
            want=2,
            on_frame=rename_the_env,
        )
    )

    assert status == 200
    snapshot, renamed = (json.loads(f.removeprefix(b"data: ")) for f in frames)
    assert snapshot["name"] is None
    assert renamed["name"] == "the new name"


def test_a_repo_cleanup_reaches_the_state_stream_as_it_lands(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 173, R2: the same for the cleanup route — the dead-weight warning a VS Code window
    # renders off the pushed record clears as the operator's tap lands, rather than standing until
    # something unrelated reconciles the env.
    env_id = "pvginkel-da-abc"
    write_env(
        metadata_store,
        env_id,
        "pvginkel/DesignAssistant",
        manifest={
            "repos": [
                {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}
            ]
        },
    )
    (metadata_store.env_dir(env_id) / "work" / "libs" / "thing" / ".git").mkdir(parents=True)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)

    def clean_up(_index: int) -> None:
        built.context.repo_cleanup_service.cleanup(env_id)

    status, _headers, frames = asyncio.run(
        drive_sse(
            built.app,
            f"/environments/{env_id}/state",
            headers=AUTH,
            want=2,
            on_frame=clean_up,
        )
    )

    assert status == 200
    snapshot, cleaned = (json.loads(f.removeprefix(b"data: ")) for f in frames)
    assert snapshot["cleanupPending"] is True
    assert cleaned["cleanupPending"] is False
    assert cleaned["issues"] == []


def test_start_session_body_is_optional(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-02 / Q2: a body-less POST, a POST carrying a cwd and a POST carrying only the first
    # instruction all pass validation (reaching the service → 409 here since the env is not
    # running), never a 422. A junk field is rejected by the model's extra="forbid". The
    # /sessions/cwds GET route is not shadowed by /sessions/{name}.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning

    no_body = client.post("/environments/pvginkel-da-abc/sessions", headers=AUTH)
    assert no_body.status_code == 409

    with_cwd = client.post(
        "/environments/pvginkel-da-abc/sessions", headers=AUTH, json={"cwd": "DA/packages"}
    )
    assert with_cwd.status_code == 409

    with_prompt = client.post(
        "/environments/pvginkel-da-abc/sessions",
        headers=AUTH,
        json={"initialPrompt": "Run the slice's test phase."},
    )
    assert with_prompt.status_code == 409

    # TS-CT-02-02: an extra body field (extra="forbid") → problem+json validation-error, not the
    # default {"detail": [...]} shape.
    junk = client.post("/environments/pvginkel-da-abc/sessions", headers=AUTH, json={"bogus": "x"})
    _assert_validation_problem(junk)

    cwds = client.get("/environments/pvginkel-da-abc/sessions/cwds", headers=AUTH)
    assert cwds.status_code == 200 and cwds.json()["configuredCwd"] == "DesignAssistant"


def test_start_session_route_hands_the_service_the_parsed_body(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The route forwards the parsed SessionStartRequest itself and never rebuilds it per field,
    # so a first instruction reaches the service with or without a cwd beside it.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, context = _client_ctx(config, settings, metadata_store)
    seen: list[SessionStartRequest | None] = []

    async def _start(_env_id: str, request: SessionStartRequest | None = None) -> SessionOpResult:
        seen.append(request)
        return SessionOpResult(name="claude-2", state=SessionState.running, session_id="8c1f")

    context.session_service.start = _start
    url = "/environments/pvginkel-da-abc/sessions"

    for body in ({"initialPrompt": "Run the tests."}, {"cwd": "DA/docs", "initialPrompt": "Go."}):
        assert client.post(url, headers=AUTH, json=body).status_code == 200
    assert client.post(url, headers=AUTH).status_code == 200

    assert seen == [
        SessionStartRequest(initial_prompt="Run the tests."),
        SessionStartRequest(cwd="DA/docs", initial_prompt="Go."),
        None,
    ]


def test_session_routes_require_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    assert client.get("/environments/pvginkel-da-abc/sessions").status_code == 401
    assert client.get("/environments/pvginkel-da-abc/sessions/cwds").status_code == 401


# --- projects (slices 076, 238) --------------------------------------------------------


def test_project_routes_are_wired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The two project routes reach the service, proving they are mounted and delegate to
    # project_service: the list answers a not-running env, the run is env-gated (409 conflict). A
    # body-less run POST must not 422.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)  # no pod in cache → provisioning
    listed = client.get("/environments/pvginkel-da-abc/projects", headers=AUTH)
    assert listed.status_code == 200
    assert listed.json() == {"projects": []}
    assert client.get("/environments/pvginkel-da-zzz/projects", headers=AUTH).status_code == 404
    for resp in (
        client.post("/environments/pvginkel-da-abc/projects/build", headers=AUTH),
        client.post(
            "/environments/pvginkel-da-abc/projects/test", headers=AUTH, json={"project": "worker"}
        ),
    ):
        assert resp.status_code == 409
        assert resp.json()["type"] == "conflict"


def test_project_run_body_rejects_extra_field(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # extra="forbid": a junk body field is a problem+json validation-error, not the default shape.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    junk = client.post(
        "/environments/pvginkel-da-abc/projects/build", headers=AUTH, json={"bogus": "x"}
    )
    _assert_validation_problem(junk)


def test_project_run_failing_command_is_200_ok_false(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level: a running env whose worker returns a FAILING command → the ①
    # run endpoint returns a 200 project-command result with ok=false (serialized by_alias:
    # exitCode), NOT an HTTP error. Resolve runs first (running env + control secret present).
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7")
    )
    built.core.secrets[f"{env_id}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )

    async def fake_run(
        _pod_ip: str, _token: str, verb: str, project: str | None
    ) -> ProjectCommandResult:
        assert (verb, project) == ("test", "worker")
        return ProjectCommandResult(
            ok=False, exit_code=1, output="worker: test    [FAILED]\n", nothing_ran=False
        )

    built.context.project_service._worker.run_project_command = fake_run  # type: ignore[method-assign]
    client = TestClient(built.app)

    resp = client.post(
        f"/environments/{env_id}/projects/test", headers=AUTH, json={"project": "worker"}
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "ok": False,
        "exitCode": 1,
        "output": "worker: test    [FAILED]\n",
        "nothingRan": False,
    }


@pytest.mark.parametrize("verb", ["build", "test", "lint"])
def test_project_run_nothing_ran_is_200_with_field_intact(
    verb: str, config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R1 at the ① route: the worker's nothing-ran JSON goes through the real WorkerClient parse and
    # the route's response_model — a normal 200, never an HTTP error, with nothingRan intact.
    env_id = "pvginkel-da-abc"
    write_env(metadata_store, env_id, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7")
    )
    built.core.secrets[f"{env_id}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )
    worker_body = {
        "ok": False,
        "exitCode": 3,
        "output": f"root: no {verb} statements — skipped\n",
        "nothingRan": True,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/projects/{verb}"
        return httpx.Response(200, json=worker_body)

    built.context.project_service._worker = WorkerClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    client = TestClient(built.app)

    resp = client.post(f"/environments/{env_id}/projects/{verb}", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json() == worker_body


def test_project_list_route_returns_200_body_for_a_stopped_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # End-to-end at the route level: a stopped env with a project.yaml on the share → the ① list
    # endpoint returns 200 with the response_model serialized camelCase (project/description/cwd/
    # repo), the shape the MCP adapter's list_projects tool reads.
    env_id = "pvginkel-da-abc"
    write_env(
        metadata_store, env_id, "pvginkel/DesignAssistant", op=EnvOp.stop, manifest=SAMPLE_MANIFEST
    )
    project_yaml = (
        metadata_store.env_dir(env_id) / "work" / "DesignAssistant" / ".kubecoder" / "project.yaml"
    )
    project_yaml.write_text(
        "projects:\n  root:\n    description: the monorepo\n  worker:\n    build: go build\n",
        encoding="utf-8",
    )
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    client = TestClient(built.app)

    resp = client.get(f"/environments/{env_id}/projects", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json() == {
        "projects": [
            {
                "project": "root",
                "description": "the monorepo",
                "cwd": "DesignAssistant",
                "repo": "DesignAssistant",
            },
            {
                "project": "worker",
                "description": None,
                "cwd": "DesignAssistant/worker",
                "repo": "DesignAssistant",
            },
        ]
    }


def test_project_routes_require_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    assert client.get("/environments/pvginkel-da-abc/projects").status_code == 401
    assert client.post("/environments/pvginkel-da-abc/projects/build").status_code == 401


# --- restart (POST /environments/{envId}/restart) --------------------------------------


def _running_pod_service(on_disk: dict[str, Any]) -> tuple[Any, Any]:
    from kubecoder_controller.podcomposer import PodComposer

    composer = PodComposer(
        config_for_restart(), "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    composed = composer.compose(
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(on_disk),
        "tok",
        "pvginkel-da-abc.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    return composed.pod, composed.service


def config_for_restart() -> ControllerConfig:
    from .conftest import SAMPLE_CONFIG

    return ControllerConfig.model_validate(SAMPLE_CONFIG)


def _restart_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    on_disk: dict[str, Any],
) -> tuple[TestClient, FakeCoreV1]:
    write_env(metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=on_disk)
    core = FakeCoreV1()
    pod, service = _running_pod_service(on_disk)
    core.pods_named["pvginkel-da-abc"] = pod
    if service is not None:
        core.services_named["pvginkel-da-abc"] = service
    context = make_context(config, settings, metadata_store, core_v1=core)
    context.cache.set_pod(
        "pvginkel-da-abc", LivePod(phase="Running", ready=True, node_name="srvk8s4")
    )
    return TestClient(create_app(context)), core


def test_restart_requires_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    assert client.post("/environments/pvginkel-da-abc/restart").status_code == 401


def test_restart_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Known env, no pod in cache → 409 conflict.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"


def test_restart_404_when_unknown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post("/environments/ghost/restart", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_restart_is_bodyless_and_answers_202_with_the_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R1 step 5: a request-less POST — there is no mode to choose — answering 202 + the
    # Environment, like start. Always 202: restart validates and then always schedules a bring-up,
    # so it never has stop's already-there 200 to answer.
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 202
    assert resp.json()["envId"] == "pvginkel-da-abc"
    # The body is `start`'s pre-bring-up snapshot, and it reads `running`: the old pod is only
    # BEING deleted, and a terminating pod is a present one to derive_status. Every client renders
    # this body, so it is pinned here rather than left to each of them to assume.
    assert resp.json()["status"] == "running"
    # the stop->start ran inline (InlineExecutor): the pod was deleted then recreated.
    assert ("pod", "pvginkel-da-abc") in core.deleted
    assert "pvginkel-da-abc" in core.pods_named


def test_restart_unreadable_catalog_is_503_through_the_route(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32 / qa_log Q10, driven THROUGH THE ROUTE rather than the service, because the failure
    # this pins is a Starlette escape: a composer refusal the route does not map leaves the app as
    # a plain 500. Assert the STATUS AND THE TYPE — a test asserting only "not 2xx" passes on
    # exactly that 500.
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    core.secrets.pop(CATALOG_SECRET_NAME)  # not made yet, or deleted

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 503
    assert resp.headers["content-type"] == "application/problem+json"
    body = resp.json()
    assert body["type"] == "secret-catalog-unavailable"
    # CT-33, the negative: the operator's config file is FINE and the problem must not say otherwise
    assert "config.yaml" not in body["title"]
    assert CATALOG_SECRET_NAME in body["detail"]
    assert ("pod", "pvginkel-da-abc") not in core.deleted  # refused before any mutation


def test_restart_catalog_missing_an_enumerated_key_is_503_through_the_route(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The second fatal condition reaches the same 503 (CT-32): a catalog that reads fine but omits
    # a key the deployment declares for itself is a deployment fault, not unprocessable input.
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    seed_secret_catalog(
        core, [k for k in SAMPLE_CATALOG_KEYS if k != "kubeconfig"], name=CATALOG_SECRET_NAME
    )

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 503
    assert resp.json()["type"] == "secret-catalog-unavailable"
    assert "kubeconfig" in resp.json()["detail"]


def test_restart_catalog_missing_a_deployment_wide_secret_key_is_503_through_the_route(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 232, ruling D1: a deployment-wide secret's key joins the keys the deployment declares
    # for itself, so a running env's restart answers the same 503 naming it, before any mutation.
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "secrets": {"JENKINS_TOKEN": "jenkins-token"}}
    )
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 503
    assert resp.json()["type"] == "secret-catalog-unavailable"
    assert "jenkins-token" in resp.json()["detail"]
    assert ("pod", "pvginkel-da-abc") not in core.deleted


def test_restart_deleted_manifest_is_422_through_the_route(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 128 / R2, driven THROUGH THE ROUTE for the same reason as the 503 pair above: the bug
    # was a Starlette escape — a manifest deleted from the checkout left the app as a plain-text
    # 500. Assert the status AND the type; "not 2xx" passes on exactly that 500.
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    (
        metadata_store.env_dir("pvginkel-da-abc")
        / "work"
        / "DesignAssistant"
        / ".kubecoder"
        / "config.yaml"
    ).unlink()

    resp = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    assert resp.status_code == 422
    assert resp.headers["content-type"] == "application/problem+json"
    body = resp.json()
    assert body["type"] == "validation-error"
    assert ".kubecoder/config.yaml" in body["title"]
    assert ".kubecoder/config.yaml" in body["detail"]
    assert ("pod", "pvginkel-da-abc") not in core.deleted  # the pod is still there to fix from


# --- the manifest check route (slice 253) -------------------------------------------------

_CHECK = "/environments/pvginkel-da-abc/manifest-check"
_CHECK_REPO = "pvginkel/DesignAssistant"


def test_manifest_check_answers_204_and_touches_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)

    resp = client.post(
        _CHECK,
        headers=AUTH,
        json={"repo": _CHECK_REPO, "manifest": yaml.safe_dump(SAMPLE_MANIFEST)},
    )

    assert resp.status_code == 204
    assert resp.content == b""
    assert core.deleted == []  # no restart rode along
    assert client.get("/environments/pvginkel-da-abc", headers=AUTH).json()["status"] == "running"


def test_manifest_check_refusal_is_restarts_422_through_the_route(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same text, once on the env's disk for restart and once in the check's body: one problem
    # document.
    refused = yaml.safe_dump({**SAMPLE_MANIFEST, "tools": [{"use": "ghost-toolchain"}]})
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    (
        metadata_store.env_dir("pvginkel-da-abc")
        / "work"
        / "DesignAssistant"
        / ".kubecoder"
        / "config.yaml"
    ).write_text(refused, encoding="utf-8")
    restarted = client.post("/environments/pvginkel-da-abc/restart", headers=AUTH)

    resp = client.post(_CHECK, headers=AUTH, json={"repo": _CHECK_REPO, "manifest": refused})

    assert resp.status_code == 422
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "validation-error"
    assert "ghost-toolchain" in resp.json()["detail"]
    assert resp.json() == restarted.json()
    assert core.deleted == []


def test_manifest_check_unreadable_catalog_is_503_through_the_route(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, core = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    core.secrets.pop(CATALOG_SECRET_NAME)

    resp = client.post(
        _CHECK,
        headers=AUTH,
        json={"repo": _CHECK_REPO, "manifest": yaml.safe_dump(SAMPLE_MANIFEST)},
    )

    assert resp.status_code == 503
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "secret-catalog-unavailable"


def test_manifest_check_404_when_unknown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    resp = client.post(
        "/environments/ghost/manifest-check",
        headers=AUTH,
        json={"repo": _CHECK_REPO, "manifest": "cwd: DesignAssistant\n"},
    )
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"repo": _CHECK_REPO},
        {"manifest": "cwd: DesignAssistant\n"},
        {"repo": _CHECK_REPO, "manifest": {"cwd": "DesignAssistant"}},
        {"repo": _CHECK_REPO, "manifest": "cwd: DesignAssistant\n", "restart": True},
        {"repo": "DesignAssistant", "manifest": "cwd: DesignAssistant\n"},
    ],
)
def test_manifest_check_refuses_a_malformed_request_with_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, body: Any
) -> None:
    client, _ = _restart_client(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)

    resp = client.post(_CHECK, headers=AUTH, json=body)

    assert resp.status_code == 422
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "validation-error"


def test_the_read_path_never_resolves_the_catalog(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-18's OTHER half — the negative the two 503 tests above do not pin. The catalog read is a
    # bring-up/restart cost by construction (only PodComposer.catalog_names() resolves it, and only
    # the bring-up and restart seams call it); an environment's PROJECTION is assembled by
    # store.EnvironmentBuilder from stored metadata plus the live cache, which holds no k8s client.
    # That property is what keeps one missing Secret from blanking every env card at once, and it is
    # convention rather than mechanism, so pin it.
    #
    # Driven by DELETING the Secret rather than by counting reads: a read-path resolution would
    # raise CatalogUnavailable, which no read route maps — these would answer 500, not 200.
    write_env(
        metadata_store, "pvginkel-da-abc", "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST
    )
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    core.secrets.pop(CATALOG_SECRET_NAME)  # not made yet, or deleted
    client = TestClient(create_app(context))

    listed = client.get("/environments", headers=AUTH)
    assert listed.status_code == 200
    assert [item["envId"] for item in listed.json()["items"]] == ["pvginkel-da-abc"]
    assert client.get("/environments/pvginkel-da-abc", headers=AUTH).status_code == 200


# --- slice 027: tunnel/open redirect + surfaced-url https rewrite (D089) ----------------

ENV_ID = "pvginkel-da-abc"
# The worker's deep link carries a query string (worker/internal/capability/codetunnel.go):
# windowId=_blank is what opens the project in a NEW local window. The fixture carries it so
# TS-01-01's Location equality pins the 307 pass-through byte-for-byte — Starlette's Location
# quoting must leave `?` and `=` alone or that assertion fails.
RAW_VSCODE_URL = "vscode://vscode-remote/tunnel+abc/work?windowId=_blank"
HTTPS_LINK = f"https://kubecoder.home/environments/{ENV_ID}/tunnel/open"


def _tunnel_ctx(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, ControllerContext]:
    # A running env so the (overridden) tunnel service has a real env to act on, plus a client that
    # does NOT auto-follow redirects so the 307 Location can be asserted.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return TestClient(create_app(context), follow_redirects=False), context


def _stub_status(result: TunnelStatus | Exception) -> Any:
    async def _status(_env_id: str) -> TunnelStatus:
        if isinstance(result, Exception):
            raise result
        return result

    return _status


def _active_status() -> TunnelStatus:
    return TunnelStatus(state=TunnelState.active, url=RAW_VSCODE_URL)


def test_tunnel_open_redirects_307_to_raw_vscode_no_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-01: an active tunnel → 307 whose Location is EXACTLY the raw vscode:// value, with NO
    # Authorization header (the route is unauthenticated, CT-01 + CT-03 no-auth half).
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(_active_status())
    resp = client.get(f"/environments/{ENV_ID}/tunnel/open")
    assert resp.status_code == 307
    assert resp.headers["location"] == RAW_VSCODE_URL
    # Spelled out, so the pin survives a fixture that loses its query string: the parameter reaches
    # the operator's browser un-encoded and un-dropped, or the deep link reuses the current window.
    assert resp.headers["location"].endswith("?windowId=_blank")


def _assert_bare_404(resp: Any) -> None:
    # The no-leak property (D2): a collapsed 404 is byte-identical, empty-bodied, NOT problem+json.
    assert resp.status_code == 404
    assert resp.content == b""
    assert not resp.headers.get("content-type", "").startswith("application/problem+json")
    try:
        body = resp.json()
    except ValueError:
        body = None
    assert not (isinstance(body, dict) and "type" in body)


def test_tunnel_open_404_when_no_url(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-02: status returns but url is None (inactive / login_required) → bare 404, no body.
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(TunnelStatus(state=TunnelState.inactive, url=None))
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/tunnel/open"))


def test_tunnel_open_404_when_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-03: an unknown env → TunnelService.status raises 404 → collapsed to a bare 404,
    # byte-identical to the other collapsed outcomes.
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(
        ProblemException(404, ProblemType.not_found, "environment 'ghost' not found")
    )
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/tunnel/open"))


def test_tunnel_open_404_when_stopped_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-04: a not-running env → 409 from the service → collapsed to a bare 404 on THIS route.
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(
        ProblemException(409, ProblemType.conflict, "environment is not running")
    )
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/tunnel/open"))


def test_tunnel_open_404_when_worker_unreachable_502(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-05: an unreachable worker → 502 from the service → collapsed to a bare 404.
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(
        ProblemException(502, ProblemType.worker_unreachable, "the environment is not responding")
    )
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/tunnel/open"))


def _tunnel_worker_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> ControllerApp:
    # A running env whose worker refuses the tunnel routes with 409 capability-unavailable (the
    # manifest leaves the capability off). Driven through the REAL TunnelService — the point is
    # that the service's mapping is what the routes see, so the worker call itself is the only stub.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    built.context.cache.set_pod(
        ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.7")
    )
    built.core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"tok").decode()}
    )

    async def refuse(_pod_ip: str, _token: str) -> TunnelStatus:
        request = httpx.Request("GET", "http://10.0.0.7:44555/capabilities/code-tunnel")
        raise httpx.HTTPStatusError(
            "Client error '409 Conflict'",
            request=request,
            response=httpx.Response(409, request=request),
        )

    built.context.tunnel_service._worker.get_tunnel = refuse  # type: ignore[method-assign]
    return built


def test_tunnel_status_route_maps_worker_409_to_capability_unavailable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 064: end-to-end at the route level, a worker-origin 409 reaches ① as the controller's
    # own problem+json carrying the capability-unavailable slug — distinct from the gate's
    # env-not-running 409 conflict — instead of escaping as a raw FastAPI 500.
    built = _tunnel_worker_409(config, settings, metadata_store)
    resp = TestClient(built.app).get(f"/environments/{ENV_ID}/tunnel", headers=AUTH)
    assert resp.status_code == 409
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["type"] == "capability-unavailable"


def test_tunnel_open_404_when_worker_returns_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The no-leak invariant on the unauthenticated route, restored by the mapping rather than by
    # widening the route's catch: this route catches ProblemException SPECIFICALLY (a genuine bug
    # must still 500), so before the mapping the worker's 409 escaped as a raw 500 — telling an
    # anonymous caller the env exists. Now it collapses like every other non-redirect outcome.
    built = _tunnel_worker_409(config, settings, metadata_store)
    client = TestClient(built.app, follow_redirects=False)
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/tunnel/open"))


def test_tunnel_open_redirects_307_even_with_invalid_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-06: an invalid bearer token still 307-redirects — the route ignores the header, proving
    # it is unauthenticated (CT-03 invalid-token half).
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(_active_status())
    resp = client.get(
        f"/environments/{ENV_ID}/tunnel/open",
        headers={"Authorization": "Bearer not-the-real-token"},
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == RAW_VSCODE_URL


def test_tunnel_get_surfaces_https_link(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01: GET .../tunnel rewrites the surfaced url to the https link, preserving state.
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(_active_status())
    resp = client.get(f"/environments/{ENV_ID}/tunnel", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["url"] == HTTPS_LINK
    assert body["state"] == "active"


def test_tunnel_get_keeps_null_url_when_inactive(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: GET .../tunnel leaves url null when there is no raw url (no link minted).
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(TunnelStatus(state=TunnelState.inactive, url=None))
    resp = client.get(f"/environments/{ENV_ID}/tunnel", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["url"] is None


def test_tunnel_post_start_surfaces_https_link(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03: POST .../tunnel (start) rewrites the surfaced url to the https link too (D3 item).
    client, context = _tunnel_ctx(config, settings, metadata_store)

    async def _start(_env_id: str) -> TunnelStatus:
        return _active_status()

    context.tunnel_service.start = _start
    resp = client.post(f"/environments/{ENV_ID}/tunnel", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["url"] == HTTPS_LINK


def test_tunnel_token_route_still_401_without_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-04: the token-protected GET .../tunnel is still rejected without a valid token — the
    # contrast to the unauthenticated /tunnel/open route (CT-03 contrast half).
    client, _ = _tunnel_ctx(config, settings, metadata_store)
    assert client.get(f"/environments/{ENV_ID}/tunnel").status_code == 401


def test_tunnel_open_location_is_raw_while_surfaced_url_is_https(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-05: for the SAME env, the redirect Location is the raw vscode:// while the surfaced GET
    # url is the https link — they are deliberately different (no loop, CT-05).
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(_active_status())

    redirect = client.get(f"/environments/{ENV_ID}/tunnel/open")
    surfaced = client.get(f"/environments/{ENV_ID}/tunnel", headers=AUTH)

    assert redirect.status_code == 307
    assert redirect.headers["location"].startswith("vscode://")
    assert redirect.headers["location"] == RAW_VSCODE_URL
    assert surfaced.json()["url"] == HTTPS_LINK
    assert redirect.headers["location"] != surfaced.json()["url"]


# --- KubeCoder's own address ------------------------------------------------------------


def _own_service(address: str) -> dict[str, Any]:
    """KubeCoder's own Service as the chart makes it: none of the labels an env's objects carry."""
    return {
        "metadata": {"name": "kubecoder-external"},
        "status": {"load_balancer": {"ingress": [{"ip": address}]}},
    }


def test_address_is_open_and_says_what_kubecoder_is_reached_at_now(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Both fields are present and null while there is no address, and follow the Service after.
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "externalBaseUrl": ""})
    settings = replace(settings, external_service="kubecoder-external")
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    client = TestClient(create_app(context))

    resp = client.get("/address")
    assert resp.status_code == 200
    assert resp.json() == {"baseUrl": None, "manualUrl": None}

    context.watch.on_event("own-service", {"type": "ADDED", "object": _own_service("192.0.2.10")})
    assert client.get("/address", headers={"Authorization": "Bearer nobody"}).json() == {
        "baseUrl": "http://192.0.2.10",
        "manualUrl": "http://192.0.2.10/help/",
    }


def test_address_is_the_configured_one_where_the_deployment_sets_it(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "externalBaseUrl": "https://kc.example.com/"}
    )
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    assert TestClient(create_app(context)).get("/address").json() == {
        "baseUrl": "https://kc.example.com",
        "manualUrl": "https://kc.example.com/help/",
    }


# --- KubeCoder's root certificate ---------------------------------------------------------


def _root_client(
    settings: Settings, metadata_store: MetadataStore, exposure: dict[str, Any]
) -> TestClient:
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "exposure": exposure})
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    return TestClient(create_app(context))


_PROXY_ANNOTATIONS = {"frontServiceAnnotations": {"edge/tls": "yes"}}


@pytest.mark.parametrize("exposure", [{}, {"dnsSuffix": "envs.example.com"}, _PROXY_ANNOTATIONS])
def test_the_root_certificate_is_open_and_answers_before_anybody_asked_for_https(
    settings: Settings, metadata_store: MetadataStore, exposure: dict[str, Any]
) -> None:
    # There is no environment here. Annotations without a suffix are no proxy: nothing could name
    # the host that it would serve.
    resp = _root_client(settings, metadata_store, exposure).get("/ca.crt")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/x-x509-ca-cert"
    assert resp.headers["content-disposition"] == 'inline; filename="KubeCoder-root.crt"'
    # The root alone, as PEM: neither the certificate that signs nor its key beside it.
    (root,) = x509.load_pem_x509_certificates(resp.content)
    assert resp.content == root.public_bytes(Encoding.PEM)
    assert root.issuer == root.subject

    restarted = _root_client(settings, metadata_store, exposure)
    assert restarted.get("/ca.crt").content == resp.content


def test_there_is_no_root_certificate_with_an_https_proxy(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    exposure = {"dnsSuffix": "envs.example.com", **_PROXY_ANNOTATIONS}
    resp = _root_client(settings, metadata_store, exposure).get("/ca.crt")

    assert (resp.status_code, resp.content) == (404, b"")
    assert not (metadata_store.root / "system").exists()


def test_a_root_certificate_that_cannot_be_read_is_a_bare_503_and_the_log_says_why(
    settings: Settings, metadata_store: MetadataStore, caplog: pytest.LogCaptureFixture
) -> None:
    exposure = {"dnsSuffix": "envs.example.com"}
    client = _root_client(settings, metadata_store, exposure)
    client.get("/ca.crt")
    (kept,) = (path for path in metadata_store.root.rglob("*.pem"))
    kept.write_text("")

    resp = client.get("/ca.crt")

    assert (resp.status_code, resp.content) == (503, b"")
    assert str(kept) in caplog.text


def test_the_tunnel_routes_surface_no_url_while_kubecoder_has_no_address(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # An active tunnel whose link would lead nowhere: the state stands, the url is null, and the raw
    # deep link is not what takes its place. The redirect itself answers as ever.
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "externalBaseUrl": ""})
    client, context = _tunnel_ctx(config, settings, metadata_store)
    context.tunnel_service.status = _stub_status(_active_status())
    body = client.get(f"/environments/{ENV_ID}/tunnel", headers=AUTH).json()
    assert (body["state"], body["url"]) == ("active", None)
    assert client.get(f"/environments/{ENV_ID}/tunnel/open").status_code == 307


# --- slice 170: ssh/open, the second unauthenticated deep-link redirect (D089) ----------

RAW_SSH_URL = (
    f"vscode://vscode-remote/ssh-remote+ubuntu@{ENV_ID}.home/work/DesignAssistant?windowId=_blank"
)
SSH_HTTPS_LINK = f"https://kubecoder.home/environments/{ENV_ID}/ssh/open"


def _ssh_ctx(
    settings: Settings, metadata_store: MetadataStore, *, dns_suffix: str = "home"
) -> tuple[TestClient, ControllerContext]:
    # A running env under a deployment WITH the transport enabled, and a client that does not
    # auto-follow redirects so the 307 Location is assertable. The worker-status cache is left
    # empty — each test seeds the sshd state it is about.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "sshd": SSHD_CONFIG_BLOCK, "exposure": {"dnsSuffix": dns_suffix}}
    )
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return TestClient(create_app(context), follow_redirects=False), context


def test_ssh_open_redirects_307_to_the_raw_deep_link_no_auth(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A running sshd → 307 whose Location is EXACTLY the raw vscode:// deep link: the env's host and
    # the path the worker reports, with NO Authorization header (the route is unauthenticated).
    client, context = _ssh_ctx(settings, metadata_store)
    seed_worker_status(
        context.worker_status_cache,
        ENV_ID,
        sshd_state="running",
        sshd_opens="/work/DesignAssistant",
    )
    resp = client.get(f"/environments/{ENV_ID}/ssh/open")
    assert resp.status_code == 307
    assert resp.headers["location"] == RAW_SSH_URL


def test_ssh_open_target_is_raw_while_the_surfaced_url_is_this_route(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The no-loop invariant (D4), the tunnel's own: the SURFACED url is this https route and the
    # REDIRECT target is the raw deep link. Swapping the two would make the route redirect to
    # itself, and the operator's tap would loop instead of opening VS Code.
    client, context = _ssh_ctx(settings, metadata_store)
    seed_worker_status(
        context.worker_status_cache,
        ENV_ID,
        sshd_state="running",
        sshd_opens="/work/DesignAssistant",
    )
    redirect = client.get(f"/environments/{ENV_ID}/ssh/open")
    surfaced = client.get(f"/environments/{ENV_ID}", headers=AUTH)
    assert redirect.headers["location"] == RAW_SSH_URL
    assert surfaced.json()["capabilities"]["sshd"]["url"] == SSH_HTTPS_LINK
    assert redirect.headers["location"] != surfaced.json()["capabilities"]["sshd"]["url"]


@pytest.mark.parametrize("state", ["awaiting-identity", "starting", "failed", "disabled"])
def test_ssh_open_404_when_the_sshd_is_not_running(
    settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # Every non-running state answers the same bare 404 — no body, no problem+json — so an
    # unauthenticated caller learns nothing about the environment behind the link.
    client, context = _ssh_ctx(settings, metadata_store)
    seed_worker_status(context.worker_status_cache, ENV_ID, sshd_state=state)
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/ssh/open"))


def test_ssh_open_goes_to_the_address_an_env_without_a_dns_name_has_now(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The host is the controller's own and as old as its watch, never as the pod: an address that
    # comes late or changes is in the next redirect, with no new word from the worker. Before it
    # there is nothing to open, and the route answers its bare 404.
    client, context = _ssh_ctx(settings, metadata_store, dns_suffix="")
    seed_worker_status(
        context.worker_status_cache,
        ENV_ID,
        sshd_state="running",
        sshd_opens="/work/DA/DA.code-workspace",
    )
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/ssh/open"))

    for address in ("192.0.2.37", "192.0.2.38"):
        context.cache.set_service(ENV_ID, LiveService(load_balancer_ip=address, ipv4=address))
        resp = client.get(f"/environments/{ENV_ID}/ssh/open")
        assert resp.status_code == 307
        assert resp.headers["location"] == (
            f"vscode://vscode-remote/ssh-remote+ubuntu@{address}"
            "/work/DA/DA.code-workspace?windowId=_blank"
        )


def test_ssh_open_404_when_the_env_has_no_worker_status_entry(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A stopped / unreachable env holds no cache entry, and an unknown env never held one: both
    # collapse to the same bare 404 as a down sshd (D2 no-leak — the route is no env-existence
    # oracle).
    client, _context = _ssh_ctx(settings, metadata_store)
    _assert_bare_404(client.get(f"/environments/{ENV_ID}/ssh/open"))
    _assert_bare_404(client.get("/environments/ghost-000000/ssh/open"))


# --- slice 085: the short, unauthenticated Headlamp logs redirect (D171) ----------------

HEADLAMP_TEMPLATE = "https://headlamp.home/c/main/pods/kubecoder-prd/{env_id}?tab=logs"


def _logs_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    template: str | None = HEADLAMP_TEMPLATE,
) -> TestClient:
    # NO env is written and the live cache is never primed: the route does no lookup, so seeding an
    # env would hide the very property these tests pin. follow_redirects=False is load-bearing —
    # it is what makes the 307 + Location assertable.
    if template is not None:
        config = config.model_copy(update={"headlamp_logs_url": template})
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    return TestClient(create_app(context), follow_redirects=False)


def test_logs_redirects_307_to_substituted_template_no_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The success shape: 307 whose Location is the configured template with {env_id} substituted,
    # with NO Authorization header — the route is unauthenticated.
    client = _logs_client(config, settings, metadata_store)
    resp = client.get(f"/logs/{ENV_ID}")
    assert resp.status_code == 307
    assert (
        resp.headers["location"]
        == f"https://headlamp.home/c/main/pods/kubecoder-prd/{ENV_ID}?tab=logs"
    )


def test_logs_404_when_template_unconfigured(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pre-chart state this ships in: no headlampLogsUrl ⇒ the app STARTS (the field is optional
    # precisely so it can) and the route returns a BARE 404 — no problem+json body, so the open
    # route leaks none of the controller's error vocabulary.
    client = _logs_client(config, settings, metadata_store, template=None)
    _assert_bare_404(client.get(f"/logs/{ENV_ID}"))


def test_logs_redirects_307_even_with_invalid_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The no-auth proof: an invalid bearer still 307s, because the route ignores the header
    # entirely. This is the assertion that stops a later refactor from quietly wrapping the route
    # in operator_only.
    client = _logs_client(config, settings, metadata_store)
    resp = client.get(f"/logs/{ENV_ID}", headers={"Authorization": "Bearer not-the-real-token"})
    assert resp.status_code == 307


def test_logs_redirects_307_for_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An env id that does not exist STILL 307s — the route resolves nothing, it substitutes. This
    # pins the no-lookup design so nobody later adds a store dependency (which would also turn an
    # open route into an env-existence oracle).
    client = _logs_client(config, settings, metadata_store)
    resp = client.get("/logs/ghost-000000")
    assert resp.status_code == 307
    assert resp.headers["location"].endswith("/ghost-000000?tab=logs")


def test_logs_redirects_307_for_non_running_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A real env with no live pod (stopped / failed) STILL 307s. Not incidental: the logs link's
    # whole purpose is an env that is NOT healthy — the bot renders it on the setup-failed block —
    # so this route must never be gated on status.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    client = _logs_client(config, settings, metadata_store)
    assert client.get(f"/logs/{ENV_ID}").status_code == 307


def test_unauthenticated_surface_is_exactly_the_known_routes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The open surface is asserted in prose in several places (app.py's module docstring, both
    # redirect comments, api-boundary.md, auth.md, the wire contract), so pin it here and let the
    # code decide. The probe is BEHAVIOURAL — call every declared route with no Authorization header
    # and see which ones fail to demand a token — not introspective over `dependencies=`. An earlier
    # introspective form of this test was wrong twice over: it scored a route as guarded if it
    # carried ANY `Depends` (auth-related or not), and its `isinstance(route, APIRoute)` filter
    # silently dropped the framework's own routes, which are precisely the ones an audit misses.
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    app = create_app(context)
    client = TestClient(app, follow_redirects=False)

    declared_open: set[str] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        probe_path = re.sub(r"\{[^}]+\}", "probe-abc123", route.path)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            if client.request(method, probe_path).status_code != 401:
                declared_open.add(f"{method} {route.path}")

    # The ten surface ① declares. Anything else reaching this set is a route that forgot its
    # guard; anything leaving it is a redirect (or /catalog, or an enrollment route) that has been
    # wrapped in one — which would break the operator's Telegram links, the in-pod catalog read, the
    # manual's own address, the download of the root certificate or the enrollment bootstrap, since
    # none of them carries a bearer. The enrollment pair is open by ruling (187/R4): a machine
    # holding no credential has none to present, and neither route mints — the approve/deny pair
    # that does is guarded, and is asserted absent from this set by being absent from it.
    assert declared_open == {
        "GET /healthz",
        "GET /readyz",
        "GET /environments/{env_id}/tunnel/open",
        "GET /environments/{env_id}/ssh/open",
        "GET /logs/{env_id}",
        "GET /catalog",
        "GET /address",
        "GET /ca.crt",
        "POST /clients/enrollments",
        "GET /clients/enrollments/{request_id}",
    }

    # NOT the whole unauthenticated surface: FastAPI serves its own documentation routes and the app
    # factory overrides none of them, so these answer without a bearer too (`/openapi.json`
    # publishes every documented path and schema). Pre-existing and outside this task's remit to
    # change — asserted so the docs' "the declared routes, plus these" scoping stays honest, and so
    # closing them (e.g. `openapi_url=None`) trips this test and the prose is updated with it.
    framework_open = {route.path for route in app.routes if not isinstance(route, APIRoute)}
    assert framework_open == {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    assert client.get("/openapi.json").status_code == 200


def test_logs_location_is_percent_quoted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The id is caller-supplied and unvalidated (there is no lookup to reject it), so pin that it
    # cannot split the response: RedirectResponse percent-quotes the Location, so a CR/LF in the
    # path segment is encoded rather than honoured as a header break.
    client = _logs_client(config, settings, metadata_store)
    resp = client.get("/logs/abc%0d%0aX-Injected:%20yes")
    assert resp.status_code == 307
    location = resp.headers["location"]
    assert "\r" not in location and "\n" not in location
    assert "X-Injected" not in resp.headers


# --- rename (POST /environments/{envId}/rename) (slice 052, TS-07) ----------------------

RENAME_ENV = "pvginkel-da-abc"


class _RecordingWorker:
    """Records every ``set_env_name`` push the rename route drives; ``raises`` forces it to fail
    (the route must STILL return 200 — the push is best-effort, CT-07)."""

    def __init__(self, *, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str]] = []  # (pod_ip, token, name)
        self._raises = raises

    async def set_env_name(self, pod_ip: str, token: str, name: str) -> None:
        self.calls.append((pod_ip, token, name))
        if self._raises is not None:
            raise self._raises


def _rename_ctx(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    running: bool = False,
    op: EnvOp = EnvOp.create,
) -> tuple[TestClient, ControllerContext]:
    write_env(
        metadata_store, RENAME_ENV, "pvginkel/DesignAssistant", op=op, manifest=SAMPLE_MANIFEST
    )
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    if running:
        # pod_ip MUST be set explicitly — a None IP makes the lenient resolve skip the push, which
        # would render any "pushed once" assertion vacuous (the default is None).
        context.cache.set_pod(
            RENAME_ENV, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.5")
        )
        core.secrets[f"{RENAME_ENV}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(b"control-tok").decode()}
        )
    return TestClient(create_app(context)), context


def test_rename_sets_name_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-01: a set → 200 with camelCase Environment whose name is the trimmed value.
    client, _ = _rename_ctx(config, settings, metadata_store)
    resp = client.post(
        f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": " my-env "}
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "my-env"


def test_rename_clear_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-02: a whitespace-only name clears → 200 with name null.
    client, _ = _rename_ctx(config, settings, metadata_store)
    client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": "set-first"})
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": " "})
    assert resp.status_code == 200
    assert resp.json()["name"] is None


@pytest.mark.parametrize("bad", ["x" * 65, "line\nbreak"])
def test_rename_invalid_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, bad: str
) -> None:
    # TS-07-03: a too-long name and a control-char name both → 422 problem+json validation-error.
    client, _ = _rename_ctx(config, settings, metadata_store)
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": bad})
    assert resp.status_code == 422
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "validation-error"


def test_rename_collision_409_name_conflict(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-04: a case-insensitive collision with another env's display label → 409 name-conflict.
    # The distinct slug (vs the deleting `conflict`) is what the bot keys its message off (BT-09).
    write_env(metadata_store, "netide-thing-def", "netide/Thing", manifest=SAMPLE_MANIFEST)
    metadata_store.set_name("netide-thing-def", "dup")
    client, _ = _rename_ctx(config, settings, metadata_store)
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": "DUP"})
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "name-conflict"


def test_rename_deleting_409_conflict_distinct_slug(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-05: a deleting env → 409 with the EXISTING `conflict` slug — and the two 409s carry
    # DIFFERENT slugs (the bot depends on telling them apart).
    client, _ = _rename_ctx(config, settings, metadata_store, op=EnvOp.delete)
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": "x"})
    assert resp.status_code == 409
    deleting_slug = resp.json()["type"]
    assert deleting_slug == "conflict"

    # the name-conflict 409 carries a DIFFERENT slug than the deleting-state 409.
    write_env(metadata_store, "other-env-aaa", "netide/Thing", manifest=SAMPLE_MANIFEST)
    metadata_store.set_name("other-env-aaa", "taken")
    write_env(metadata_store, "live-env-bbb", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    conflict = client.post(
        "/environments/live-env-bbb/rename", headers=AUTH, json={"name": "taken"}
    )
    assert conflict.json()["type"] == "name-conflict" != deleting_slug


def test_rename_unknown_env_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-06: unknown env → 404 not-found.
    client, _ = _rename_ctx(config, settings, metadata_store)
    resp = client.post("/environments/ghost/rename", headers=AUTH, json={"name": "x"})
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


def test_rename_requires_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A body-less unauthenticated POST → 401 (the route is guarded).
    client, _ = _rename_ctx(config, settings, metadata_store)
    assert client.post(f"/environments/{RENAME_ENV}/rename", json={"name": "x"}).status_code == 401


def test_rename_running_pushes_to_worker_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-07: a running env (pod_ip SET) → the worker push is attempted exactly once with the
    # trimmed name + the control token; the route returns 200.
    client, context = _rename_ctx(config, settings, metadata_store, running=True)
    worker = _RecordingWorker()
    context.rename_service._worker = worker
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": " live "})
    assert resp.status_code == 200
    assert worker.calls == [("10.0.0.5", "control-tok", "live")]


def test_rename_running_push_failure_still_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-07: a forced push failure on a running env is swallowed — the route STILL returns 200
    # (the name is durable in metadata regardless, CT-07).
    client, context = _rename_ctx(config, settings, metadata_store, running=True)
    worker = _RecordingWorker(raises=WorkerUnreachable("connection refused"))
    context.rename_service._worker = worker
    resp = client.post(f"/environments/{RENAME_ENV}/rename", headers=AUTH, json={"name": "live"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "live"
    assert worker.calls == [("10.0.0.5", "control-tok", "live")]  # the push WAS attempted


# --- EP-01 repo cleanup route (slice 058, TS-09, D122) ----------------------------------

_EP01_SHARED = {
    "url": "https://github.com/netide/Thing.git",
    "path": "libs/thing",
    "shared": True,
}


def _ep01_client(config, settings, metadata_store) -> TestClient:
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    return TestClient(create_app(context))


def test_ep01_deletes_every_copy_and_returns_updated_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-01 (CT-14): a BODYLESS POST → 200 with the updated Environment; every reported copy is
    # gone (here a shadowed checkout and an orphaned clone, removed by the one call).
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_EP01_SHARED]})
    copy = metadata_store.env_dir("proj-a1b2c3") / "work" / "libs" / "thing"
    (copy / ".git").mkdir(parents=True)
    clone = metadata_store.env_dir("proj-a1b2c3").parent.parent / "repos" / "stale-one"
    (clone / ".git").mkdir(parents=True)
    client = _ep01_client(config, settings, metadata_store)

    resp = client.post("/environments/proj-a1b2c3/repos/cleanup", headers=AUTH)

    assert resp.status_code == 200
    # the wire-level half of "returns updated env": the RESPONSE reflects the removal, not just the
    # disk — the env's channel + flag, and beside them the copies this call removed.
    assert resp.json()["cleanupPending"] is False
    assert resp.json()["issues"] == []
    assert sorted((c["kind"], c["location"]) for c in resp.json()["removedCopies"]) == [
        ("orphaned", "stale-one"),
        ("shadowed", "libs/thing"),
    ]
    assert not copy.exists()
    assert not clone.exists()


def test_ep01_requires_operator_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    client = _ep01_client(config, settings, metadata_store)
    resp = client.post("/environments/proj-a1b2c3/repos/cleanup")
    assert resp.status_code == 401  # operator_only route


def test_ep01_unknown_env_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-05: unknown env → 404.
    client = _ep01_client(config, settings, metadata_store)
    resp = client.post("/environments/ghost-abc123/repos/cleanup", headers=AUTH)
    assert resp.status_code == 404


def test_ep01_ignores_a_body_from_an_old_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-14: the handler declares no body, so FastAPI never reads one — a client still POSTing the
    # retired {kind, location} selector is IGNORED, not rejected (no 422), and gets the bulk action.
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_EP01_SHARED]})
    copy = metadata_store.env_dir("proj-a1b2c3") / "work" / "libs" / "thing"
    (copy / ".git").mkdir(parents=True)
    client = _ep01_client(config, settings, metadata_store)

    resp = client.post(
        "/environments/proj-a1b2c3/repos/cleanup",
        headers=AUTH,
        json={"kind": "bogus", "location": "ghost-slug"},
    )

    assert resp.status_code == 200
    assert not copy.exists()


def test_ep01_refused_copy_is_409_problem_json(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The bulk contract's one refusal, at ROUTE level: a reported copy the delete guard refuses
    # renders as 409 application/problem+json with the `conflict` slug — and this is where the
    # operator-facing detail (both counts, no claim of a partial success that did not happen)
    # actually reaches the wire, through anyio.to_thread.run_sync and the problem handler.
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    outside = metadata_store.root.parent / "outside-tree"
    (outside / ".git").mkdir(parents=True)
    repos = metadata_store.env_dir("proj-a1b2c3").parent.parent / "repos"
    repos.mkdir(parents=True)
    (repos / "escaper").symlink_to(outside)
    client = _ep01_client(config, settings, metadata_store)

    resp = client.post("/environments/proj-a1b2c3/repos/cleanup", headers=AUTH)

    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"
    assert resp.json()["detail"].startswith("0 of 1 leftover repository copies removed;")
    assert resp.json()["removedCopies"] == []
    assert [(c["kind"], c["location"]) for c in resp.json()["leftInPlaceCopies"]] == [
        ("orphaned", "escaper")
    ]
    assert (outside / ".git").exists()  # nothing outside the tree was touched


def test_ep01_no_dead_weight_is_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-14: nothing to remove is a success with the unchanged env, never a 409 — the per-copy
    # "not a currently-reported copy" refusal has no bulk equivalent.
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    client = _ep01_client(config, settings, metadata_store)
    resp = client.post("/environments/proj-a1b2c3/repos/cleanup", headers=AUTH)
    assert resp.status_code == 200
    # the only assertion beyond the status code — without it this passes on a route that does
    # nothing. The env came back with nothing reported and nothing left to act on.
    assert resp.json()["cleanupPending"] is False
    assert resp.json()["issues"] == []
    assert resp.json()["removedCopies"] == []


# --- the named-client credential lifecycle (187) -----------------------------------------


def _clients_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, ControllerContext]:
    # No env and no repo fetcher: these routes read the two client halves and nothing else.
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    return TestClient(create_app(context)), context


def test_mint_returns_the_credential_exactly_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07/V03: the mint route stores a hash and hands the credential back on that one response.
    # It resolves as an unrestricted named client from then on (V04), and no later read of any
    # surface — the list route, the store's own record set — carries it again.
    client, context = _clients_client(config, settings, metadata_store)

    resp = client.post("/clients", headers=AUTH, json={"name": "laptop"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "laptop" and body["replaced"] is False
    credential = body["credential"]
    minted = {"Authorization": f"Bearer {credential}"}
    assert client.get("/environments", headers=minted).status_code == 200
    listed = client.get("/clients", headers=AUTH)
    assert credential not in listed.text
    assert credential not in context.client_credentials.path.read_text()


def test_mint_normalises_the_requested_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The record is stored under the canonical spelling, and the response says which — so a caller
    # that asked for `MacBook` knows the name to revoke it by later.
    client, _ = _clients_client(config, settings, metadata_store)

    resp = client.post("/clients", headers=AUTH, json={"name": "  MacBook  "})

    assert resp.status_code == 200 and resp.json()["name"] == "macbook"
    assert client.delete("/clients/macbook", headers=AUTH).status_code == 204


def test_minting_an_existing_name_replaces_the_record_and_says_so(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18: the mint route is the second door into the store and it replaces exactly as an approved
    # re-enrolment does — one record per name, the displaced credential dead immediately, and the
    # caller told rather than left to find out.
    client, _ = _clients_client(config, settings, metadata_store)
    first = client.post("/clients", headers=AUTH, json={"name": "laptop"}).json()

    second = client.post("/clients", headers=AUTH, json={"name": "laptop"})

    assert second.status_code == 200 and second.json()["replaced"] is True
    old = {"Authorization": f"Bearer {first['credential']}"}
    new = {"Authorization": f"Bearer {second.json()['credential']}"}
    assert client.get("/environments", headers=old).status_code == 401
    assert client.get("/environments", headers=new).status_code == 200
    names = [item["name"] for item in client.get("/clients", headers=AUTH).json()["items"]]
    assert names.count("laptop") == 1


@pytest.mark.parametrize("requested", ["bot", "BOT", " Bot "])
def test_mint_refuses_a_chart_provisioned_name(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    requested: str,
) -> None:
    # V19: those names key durable per-client state, so the store never holds a second record under
    # one. The comparison is the registry's normalisation, not `==` — `BOT` collides with the
    # static `bot` for a human and must collide here too.
    client, context = _clients_client(config, settings, metadata_store)

    resp = client.post("/clients", headers=AUTH, json={"name": requested})

    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"
    assert context.client_credentials.names == ()
    assert client.get("/environments", headers=AUTH).status_code == 200  # `bot` still resolves


@pytest.mark.parametrize("requested", ["", "   ", "-laptop", "my laptop", "lap/top", "l" * 41])
def test_mint_refuses_a_name_the_wire_check_rejects(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    requested: str,
) -> None:
    # The wire-level charset/length check the store does not make. A name reaches Telegram prompts,
    # log lines and the share's JSON, so it is checked rather than trusted.
    client, context = _clients_client(config, settings, metadata_store)

    resp = client.post("/clients", headers=AUTH, json={"name": requested})

    assert resp.status_code == 422
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "validation-error"
    assert context.client_credentials.names == ()


def test_list_clients_covers_both_halves_and_says_which_is_which(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V08: every named client, the two chart-provisioned ones included, each carrying the `source`
    # that says whether it is revocable here — the bot's clients screen must not guess from a name.
    client, _ = _clients_client(config, settings, metadata_store)
    client.post("/clients", headers=AUTH, json={"name": "laptop"})

    resp = client.get("/clients", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json() == {
        "items": [
            {"name": "bot", "source": "static"},
            {"name": "laptop", "source": "minted"},
            {"name": "mcp", "source": "static"},
        ]
    }


def test_revoke_takes_effect_on_the_next_request(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V26/V05: immediate, no controller restart — one app, one process. The credential worked on
    # the request before the revoke and fails on the one after it.
    client, _ = _clients_client(config, settings, metadata_store)
    credential = client.post("/clients", headers=AUTH, json={"name": "laptop"}).json()["credential"]
    minted = {"Authorization": f"Bearer {credential}"}
    assert client.get("/environments", headers=minted).status_code == 200

    assert client.delete("/clients/laptop", headers=AUTH).status_code == 204

    assert client.get("/environments", headers=minted).status_code == 401
    names = [item["name"] for item in client.get("/clients", headers=AUTH).json()["items"]]
    assert names == ["bot", "mcp"]


def test_revoke_refuses_a_chart_provisioned_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V26: refused rather than silently doing nothing — a 204 here would read as a revocation that
    # took, while the chart-provisioned credential kept working. 182b's restart-to-revoke stands.
    client, _ = _clients_client(config, settings, metadata_store)

    resp = client.delete("/clients/bot", headers=AUTH)

    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"
    assert client.get("/environments", headers=AUTH).status_code == 200


def test_revoke_an_unheld_name_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _clients_client(config, settings, metadata_store)

    resp = client.delete("/clients/ghost", headers=AUTH)

    assert resp.status_code == 404
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "not-found"


def test_every_write_route_refuses_an_unreadable_store_and_leaves_the_file_alone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06 (190): a store that never read its file closes all three write routes with a STATED
    # answer — never a 500, never a silent success — and the refused approval leaves its enrollment
    # request pending rather than spent, so it stays answerable for the rest of its TTL. The file
    # the controller could not read is still on disk, byte for byte, afterwards.
    minting, context = _clients_client(config, settings, metadata_store)
    minting.post("/clients", headers=AUTH, json={"name": "laptop"})
    chart = minting.post("/clients", headers=AUTH, json={"name": "bot"}).json()
    path, before = context.client_credentials.path, context.client_credentials.path.read_bytes()

    # A second controller over the same share, opening it after the fault: the store is read once,
    # at construction, so this is the whole process's condition and not one call's.
    path.chmod(0o000)
    client, _ = _clients_client(config, settings, metadata_store)
    ticket = client.post("/clients/enrollments", json={"name": "desktop"}).json()
    poll = f"/clients/enrollments/{ticket['requestId']}"

    refusals = [
        client.post("/clients", headers=AUTH, json={"name": "newbox"}),
        client.delete("/clients/laptop", headers=AUTH),
        client.post(f"{poll}/approve", headers=AUTH),
    ]

    for resp in refusals:
        assert resp.status_code == 409
        assert resp.headers["content-type"] == "application/problem+json"
        assert resp.json()["type"] == "conflict"
        assert resp.json()["title"] == "the minted client store is unreadable"
        assert "restarted" in resp.json()["detail"]
    # Told apart from the chart-provisioned refusal, which is about the name and is fixed by
    # choosing another one — same status and slug, a different answer.
    assert chart["title"] != refusals[0].json()["title"]
    # Still answerable: `issue` raises before the request is marked approved.
    assert client.get(poll).json()["state"] == "pending"

    path.chmod(0o644)
    assert path.read_bytes() == before


def test_the_client_routes_are_operator_guarded(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04: every one of them is `operator_only`, so an absent or unknown bearer is a 401 — nothing
    # in the credential lifecycle is reachable without one.
    client, _ = _clients_client(config, settings, metadata_store)
    wrong = {"Authorization": "Bearer wrong"}

    for headers in ({}, wrong):
        assert client.get("/clients", headers=headers).status_code == 401
        assert client.post("/clients", headers=headers, json={"name": "x"}).status_code == 401
        assert client.delete("/clients/x", headers=headers).status_code == 401


def test_no_log_line_carries_a_minted_credential(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The line the registry holds: a name is loggable, a credential and its digest are not. Capture
    # the whole controller logger tree at DEBUG so a line added anywhere under it is covered.
    client, context = _clients_client(config, settings, metadata_store)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller"):
        body = client.post("/clients", headers=AUTH, json={"name": "laptop"}).json()
        client.delete("/clients/laptop", headers=AUTH)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert body["credential"] not in logged
    assert credential_digest(body["credential"]).hex() not in logged
    assert "laptop" in logged  # the lifecycle IS audited — by name, which is the loggable half


# --- client enrollment: the bootstrap for a machine holding no credential (187) -----------


def _enrollment_client(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    enrollments: PendingEnrollments | None = None,
) -> tuple[TestClient, ControllerContext]:
    context = make_context(
        config, settings, metadata_store, core_v1=FakeCoreV1(), enrollments=enrollments
    )
    return TestClient(create_app(context)), context


def _enroll(client: TestClient, name: str) -> dict[str, Any]:
    resp = client.post("/clients/enrollments", json={"name": name})
    assert resp.status_code == 200
    return resp.json()


def test_enrollment_runs_end_to_end_without_the_client_ever_holding_a_bearer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V09/V12/V16: the whole R4 flow from the asking machine's side — park with NO Authorization
    # header, poll while it waits, and collect the credential once the operator approves. The
    # credential resolves as an unrestricted named client from then on (V04).
    client, context = _enrollment_client(config, settings, metadata_store)

    ticket = _enroll(client, "laptop")

    # The ticket carries what the machine displays and polls by, and NOTHING about the client set:
    # `replacesExisting` is the operator's to see in the prompt, not an unauthenticated caller's.
    assert set(ticket) == {"requestId", "verificationCode", "name"}
    assert ticket["name"] == "laptop" and ticket["verificationCode"].isdigit()
    poll = f"/clients/enrollments/{ticket['requestId']}"
    assert client.get(poll).json() == {"state": "pending", "name": "laptop", "credential": None}

    assert client.post(f"{poll}/approve", headers=AUTH).status_code == 204

    answered = client.get(poll).json()
    assert answered["state"] == "approved" and answered["name"] == "laptop"
    minted = {"Authorization": f"Bearer {answered['credential']}"}
    assert client.get("/environments", headers=minted).status_code == 200
    assert context.client_credentials.names == ("laptop",)
    # V12: burnt — the credential is on the wire exactly once, and a lost poll is `gone` (V16).
    assert client.get(poll).json() == {"state": "gone", "name": None, "credential": None}


def test_a_denied_enrollment_says_denied_and_mints_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V16: `denied` is a distinct outcome from `gone`, because asking again is the recovery and the
    # client can only offer it if it is told which happened.
    client, context = _enrollment_client(config, settings, metadata_store)
    ticket = _enroll(client, "laptop")
    poll = f"/clients/enrollments/{ticket['requestId']}"

    assert client.post(f"{poll}/deny", headers=AUTH).status_code == 204

    assert client.get(poll).json() == {"state": "denied", "name": "laptop", "credential": None}
    assert context.client_credentials.names == ()
    # Answered once and for all: the denial cannot be talked back into an approval.
    assert client.post(f"{poll}/approve", headers=AUTH).status_code == 404


def test_answering_a_request_that_is_no_longer_pending_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The bot renders a prompt into a chat and the operator may tap it much later — after the TTL,
    # or after the other button. It learns the request is gone rather than reporting an approval
    # that minted nothing.
    client, _ = _enrollment_client(config, settings, metadata_store)

    for verb in ("approve", "deny"):
        resp = client.post(f"/clients/enrollments/never-held/{verb}", headers=AUTH)
        assert resp.status_code == 404
        assert resp.headers["content-type"] == "application/problem+json"
        assert resp.json()["type"] == "not-found"


def test_the_enrollment_answer_routes_are_operator_guarded(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V14/R4: the open pair parks and collects; the pair that MINTS takes a bearer, so no LAN
    # caller can approve its own request.
    client, context = _enrollment_client(config, settings, metadata_store)
    ticket = _enroll(client, "laptop")
    poll = f"/clients/enrollments/{ticket['requestId']}"

    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert client.post(f"{poll}/approve", headers=headers).status_code == 401
        assert client.post(f"{poll}/deny", headers=headers).status_code == 401

    assert context.client_credentials.names == ()
    assert client.get(poll).json()["state"] == "pending"


@pytest.mark.parametrize("requested", ["bot", "BOT", " Bot "])
def test_enrollment_cannot_claim_a_chart_provisioned_name(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    requested: str,
) -> None:
    # V19: refused when the request is MADE, so the operator is never shown a prompt that would be
    # wrong to approve. The comparison is the registry's normalisation, not `==`.
    client, context = _enrollment_client(config, settings, metadata_store)

    resp = client.post("/clients/enrollments", json={"name": requested})

    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["type"] == "conflict"
    assert context.client_credentials.names == ()
    assert client.get("/environments", headers=AUTH).status_code == 200  # `bot` still resolves


@pytest.mark.parametrize("requested", ["", "   ", "-laptop", "my laptop", "lap/top", "l" * 41])
def test_enrollment_refuses_a_name_the_wire_check_rejects(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    requested: str,
) -> None:
    # The same wire-level check the mint route makes — one spelling of the rule, on both doors into
    # the store. A name reaches Telegram prompts, log lines and the share's JSON.
    client, _ = _enrollment_client(config, settings, metadata_store)

    resp = client.post("/clients/enrollments", json={"name": requested})

    assert resp.status_code == 422
    assert resp.json()["type"] == "validation-error"


def test_approving_a_re_enrolment_replaces_the_existing_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18: a re-imaged laptop enrols under the name it already holds; approving mints a fresh
    # credential and the old one stops working immediately, with no separate revoke step.
    client, _ = _enrollment_client(config, settings, metadata_store)
    minted = client.post("/clients", headers=AUTH, json={"name": "laptop"}).json()
    old = {"Authorization": f"Bearer {minted['credential']}"}
    ticket = _enroll(client, "laptop")
    poll = f"/clients/enrollments/{ticket['requestId']}"

    assert client.post(f"{poll}/approve", headers=AUTH).status_code == 204

    new = {"Authorization": f"Bearer {client.get(poll).json()['credential']}"}
    assert client.get("/environments", headers=old).status_code == 401
    assert client.get("/environments", headers=new).status_code == 200
    names = [item["name"] for item in client.get("/clients", headers=AUTH).json()["items"]]
    assert names.count("laptop") == 1


def test_the_pending_cap_refuses_the_new_request(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V13: an unauthenticated route feeds the pending set, so it is bounded — and reaching the
    # bound refuses the arrival rather than displacing a request the operator may be answering.
    client, _ = _enrollment_client(
        config, settings, metadata_store, enrollments=PendingEnrollments(capacity=1)
    )
    ticket = _enroll(client, "laptop")

    resp = client.post("/clients/enrollments", json={"name": "desktop"})

    assert resp.status_code == 409
    assert resp.json()["type"] == "conflict"
    assert client.get(f"/clients/enrollments/{ticket['requestId']}").json()["state"] == "pending"


def test_no_log_line_carries_an_enrolled_credential(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # V03: the enrollment path is the second door into the store, audited by name exactly like the
    # mint route — never by credential, digest or request id (the id is the handoff's only secret).
    client, _ = _enrollment_client(config, settings, metadata_store)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller"):
        ticket = _enroll(client, "laptop")
        poll = f"/clients/enrollments/{ticket['requestId']}"
        client.post(f"{poll}/approve", headers=AUTH)
        credential = client.get(poll).json()["credential"]

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert credential not in logged
    assert credential_digest(credential).hex() not in logged
    assert ticket["requestId"] not in logged
    assert "laptop" in logged  # the lifecycle IS audited — by name, which is the loggable half


def test_a_parked_enrollment_is_announced_on_the_fleet_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V10/V21 at the route level: parking a request puts an `event: enrollment` frame on the one
    # subscription the bot already holds — everything the approve/deny prompt renders, so answering
    # it needs no follow-up fetch. Driven through the wired composition root, which is where the
    # route's publish is hung.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    client = TestClient(built.app)
    parked: dict[str, Any] = {}

    def park_a_request() -> None:
        parked.update(_enroll(client, "laptop"))

    status, _headers, frames = asyncio.run(
        drive_sse(built.app, "/stream", headers=AUTH, want=2, on_open=park_a_request)
    )

    assert status == 200
    head, _, payload = _past_the_usage_seed(frames)[0].partition(b"\ndata: ")
    assert head == b"event: enrollment"
    assert json.loads(payload) == {
        "requestId": parked["requestId"],
        "name": "laptop",
        "verificationCode": parked["verificationCode"],
        "replacesExisting": False,
    }


def test_a_client_attaching_while_a_request_is_parked_is_handed_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: the bot reconnects on its own backoff and keeps no cursor, so a request announced while
    # it was away would strand — no prompt for the operator, and the machine polling until the TTL.
    # This pins the seed at the COMPOSED root: the hub reads the same pending set the route parks
    # into, and a hub nobody wired that onto would answer this connect with nothing.
    built = build_controller_app(metadata_store=metadata_store, config=config, settings=settings)
    client = TestClient(built.app)
    ticket = _enroll(client, "laptop")

    status, _headers, frames = asyncio.run(drive_sse(built.app, "/stream", headers=AUTH, want=2))

    assert status == 200
    payload = json.loads(_past_the_usage_seed(frames)[0].partition(b"\ndata: ")[2])
    assert payload["requestId"] == ticket["requestId"]

    # Answered, it is settled: the next attach is owed nothing, so no second prompt is raised.
    deny = client.post(f"/clients/enrollments/{ticket['requestId']}/deny", headers=AUTH)
    assert deny.status_code == 204
    _status, _headers, frames = asyncio.run(
        drive_sse(
            built.app,
            "/stream",
            headers=AUTH,
            want=2,
            on_open=lambda: _enroll(client, "desktop"),
        )
    )
    announced = _past_the_usage_seed(frames)[0]
    assert json.loads(announced.partition(b"\ndata: ")[2])["name"] == "desktop"


# --- env files (slice 245): the env's /work straight off the share ------------------------------

FILES_ENV = "kubecoderapp-kubecoder-abc123"


def _files_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, Path]:
    """An env with no pod at all — nothing the file routes answer goes through one — and its
    ``work/`` folder on the share."""
    write_env(metadata_store, FILES_ENV, "KubeCoderApp/KubeCoder", manifest={"cwd": "KubeCoder"})
    client, _context = _client_ctx(config, settings, metadata_store)
    return client, metadata_store.env_dir(FILES_ENV) / "work"


def test_file_read_returns_raw_bytes_and_their_hash_with_no_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, work = _files_client(config, settings, metadata_store)
    data = b"\x00\x01binary attachment\xff"
    (work / "KubeCoder" / "attachment.bin").write_bytes(data)
    resp = client.get(
        f"/environments/{FILES_ENV}/file",
        params={"path": "/work/KubeCoder/attachment.bin"},
        headers=AUTH,
    )
    assert resp.status_code == 200
    assert resp.content == data
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers[CONTENT_SHA256_HEADER] == hashlib.sha256(data).hexdigest()


def test_file_read_of_a_running_env(client: TestClient, metadata_store: MetadataStore) -> None:
    # The fixture's env has a Running pod; the read is the same disk read, not a worker call.
    work = metadata_store.env_dir("pvginkel-da-abc") / "work"
    (work / "DesignAssistant" / "notes.md").write_text("notes", encoding="utf-8")
    resp = client.get(
        "/environments/pvginkel-da-abc/file",
        params={"path": "/work/DesignAssistant/notes.md"},
        headers=AUTH,
    )
    assert resp.status_code == 200 and resp.content == b"notes"


def test_file_list_and_find_answer_the_camel_case_shapes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, work = _files_client(config, settings, metadata_store)
    (work / "KubeCoder" / "docs").mkdir()
    (work / "KubeCoder" / "README.md").write_text("x", encoding="utf-8")
    listing = client.get(
        f"/environments/{FILES_ENV}/files", params={"path": "/work/KubeCoder"}, headers=AUTH
    )
    assert listing.status_code == 200
    assert listing.json() == {
        "files": [
            {"path": "/work/KubeCoder/.kubecoder/", "isDirectory": True},
            {"path": "/work/KubeCoder/docs/", "isDirectory": True},
            {"path": "/work/KubeCoder/README.md", "isDirectory": False},
        ],
        "totalCount": 3,
        "limitHit": False,
    }
    # The path defaults to /work.
    root = client.get(f"/environments/{FILES_ENV}/files", headers=AUTH)
    assert root.json()["files"] == [{"path": "/work/KubeCoder/", "isDirectory": True}]
    found = client.get(
        f"/environments/{FILES_ENV}/files/find", params={"pattern": "**/*.md"}, headers=AUTH
    )
    assert found.status_code == 200
    assert found.json() == {
        "pattern": "**/*.md",
        "files": ["/work/KubeCoder/README.md"],
        "totalCount": 1,
        "limitHit": False,
        "skipped": 0,
        "truncated": False,
    }


def test_file_write_and_delete_round_trip_with_no_pod(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: None)  # the home uid needs root
    client, work = _files_client(config, settings, metadata_store)
    url = f"/environments/{FILES_ENV}/file"
    params = {"path": "/work/KubeCoder/docs/decision.md"}
    created = client.put(url, params=params, content=b"the asks", headers=AUTH)
    assert created.status_code == 204 and created.content == b""
    asks = created.headers[CONTENT_SHA256_HEADER]
    assert asks == hashlib.sha256(b"the asks").hexdigest()
    read = client.get(url, params=params, headers=AUTH)
    assert read.content == b"the asks" and read.headers[CONTENT_SHA256_HEADER] == asks
    # The read's hash guards the overwrite; once the file moved on it is a conflict.
    answered = client.put(
        url, params={**params, "expectedSha256": asks}, content=b"the answers", headers=AUTH
    )
    assert answered.status_code == 204
    assert answered.headers[CONTENT_SHA256_HEADER] == hashlib.sha256(b"the answers").hexdigest()
    stale = client.put(url, params={**params, "expectedSha256": asks}, content=b"x", headers=AUTH)
    assert (stale.status_code, stale.json()["type"]) == (409, "conflict")
    assert (work / "KubeCoder" / "docs" / "decision.md").read_bytes() == b"the answers"
    deleted = client.delete(url, params=params, headers=AUTH)
    assert deleted.status_code == 204 and deleted.content == b""
    assert client.get(url, params=params, headers=AUTH).status_code == 404


def test_file_write_refuses_a_body_over_the_cap_before_writing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, work = _files_client(config, settings, metadata_store)
    resp = client.put(
        f"/environments/{FILES_ENV}/file",
        params={"path": "/work/KubeCoder/big/attachment.bin"},
        content=b"x" * (16 * 1024 * 1024 + 1),
        headers=AUTH,
    )
    assert (resp.status_code, resp.json()["type"]) == (413, "file-too-large")
    assert resp.json()["maxBytes"] == 16 * 1024 * 1024
    assert not (work / "KubeCoder" / "big").exists()


@pytest.mark.parametrize(
    ("method", "query"),
    [
        ("PUT", "/file"),
        ("PUT", "/file?path=/work/x&expectedSha256=ABC"),
        ("PUT", "/file?path=/work/x&expectedSha256=" + "A" * 64),
        ("DELETE", "/file"),
    ],
)
def test_file_write_and_delete_validate_their_query(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    method: str,
    query: str,
) -> None:
    client, _work = _files_client(config, settings, metadata_store)
    resp = client.request(method, f"/environments/{FILES_ENV}{query}", content=b"x", headers=AUTH)
    assert (resp.status_code, resp.json()["type"]) == (422, "validation-error")


def test_file_write_and_delete_answer_their_refusals_as_problems(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _work = _files_client(config, settings, metadata_store)
    url = f"/environments/{FILES_ENV}/file"
    cases = [
        ("PUT", "/etc/passwd", 403, "path-outside-work"),
        ("PUT", "/work/KubeCoder", 409, "not-a-file"),
        ("DELETE", "/work/KubeCoder", 409, "not-a-file"),
        ("DELETE", "/work/KubeCoder/nope.md", 404, "not-found"),
        ("DELETE", "/work/../metadata.json", 403, "path-outside-work"),
    ]
    for method, path, status, slug in cases:
        resp = client.request(method, url, params={"path": path}, content=b"x", headers=AUTH)
        assert (resp.status_code, resp.json()["type"]) == (status, slug), (method, path)
    ghost = client.put(
        "/environments/pvginkel-ghost-000000/file", params={"path": "/work/x"}, headers=AUTH
    )
    assert (ghost.status_code, ghost.json()["type"]) == (404, "not-found")


def test_file_writes_and_deletes_stay_out_of_the_controllers_own_work_on_the_tree(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A start queues its bring-up and a delete its teardown: neither may overlap a write or a
    # delete, and reads go on throughout.
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: None)
    write_env(
        metadata_store,
        FILES_ENV,
        "KubeCoderApp/KubeCoder",
        op=EnvOp.stop,
        manifest={"cwd": "KubeCoder"},
    )
    executor = DeferredExecutor()
    context = make_context(config, settings, metadata_store, executor=executor)
    client = TestClient(create_app(context))
    work = metadata_store.env_dir(FILES_ENV) / "work"
    (work / "KubeCoder" / "notes.md").write_text("notes", encoding="utf-8")
    url = f"/environments/{FILES_ENV}/file"
    notes = {"path": "/work/KubeCoder/notes.md"}

    def refused(title: str) -> None:
        for method in ("PUT", "DELETE"):
            resp = client.request(method, url, params=notes, content=b"x", headers=AUTH)
            assert (resp.status_code, resp.json()["type"]) == (409, "conflict"), method
            assert title in resp.json()["title"]
        assert client.get(url, params=notes, headers=AUTH).content == b"notes"

    assert client.post(f"/environments/{FILES_ENV}/start", headers=AUTH).status_code == 202
    refused("building or removing")
    executor.run_pending()
    assert client.put(url, params=notes, content=b"notes", headers=AUTH).status_code == 204

    assert client.delete(f"/environments/{FILES_ENV}", headers=AUTH).status_code == 202
    refused("building or removing")


@pytest.mark.parametrize(
    "query",
    [
        "/files?limit=1001",
        "/files?limit=0",
        "/files?offset=-1",
        "/files/find?pattern=/work/**&limit=201",
        "/files/find",
        "/file",
    ],
)
def test_file_routes_validate_their_query(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, query: str
) -> None:
    client, _work = _files_client(config, settings, metadata_store)
    resp = client.get(f"/environments/{FILES_ENV}{query}", headers=AUTH)
    assert resp.status_code == 422
    assert resp.json()["type"] == "validation-error"


def test_file_routes_answer_their_refusals_as_problems(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, work = _files_client(config, settings, metadata_store)
    over = work / "big.bin"
    over.touch()
    os.truncate(over, 16 * 1024 * 1024 + 1)
    cases = [
        ("/environments/pvginkel-ghost-000000/file", {"path": "/work/x"}, 404, "not-found"),
        (f"/environments/{FILES_ENV}/file", {"path": "/work/nope"}, 404, "not-found"),
        (f"/environments/{FILES_ENV}/file", {"path": "/etc/passwd"}, 403, "path-outside-work"),
        (f"/environments/{FILES_ENV}/file", {"path": "/work/big.bin"}, 413, "file-too-large"),
        (f"/environments/{FILES_ENV}/file", {"path": "/work/KubeCoder"}, 409, "not-a-file"),
        (
            f"/environments/{FILES_ENV}/files",
            {"path": "/work/big.bin"},
            409,
            "not-a-directory",
        ),
        (
            f"/environments/{FILES_ENV}/files/find",
            {"pattern": "/work/[ab]"},
            422,
            "validation-error",
        ),
        (
            f"/environments/{FILES_ENV}/files/find",
            {"pattern": "/etc/*"},
            403,
            "path-outside-work",
        ),
    ]
    for url, params, status, slug in cases:
        resp = client.get(url, params=params, headers=AUTH)
        assert (resp.status_code, resp.json()["type"]) == (status, slug), (url, params)
        assert resp.headers["content-type"] == "application/problem+json"


# --- slice 251: GET /usage — the subscription's usage as the poll last read it ------------------

USAGE_ENDPOINT_BODY = json.loads(
    (Path(__file__).parent / "fixtures" / "usage_endpoint_response.json").read_text()
)
USAGE_TAKEN_AT = datetime(2026, 10, 26, 19, 51, 20, 524890, tzinfo=UTC)


def _usage_app(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    clock: Callable[[], datetime] = lambda: USAGE_TAKEN_AT,
    content: bytes = json.dumps(USAGE_ENDPOINT_BODY).encode(),
) -> tuple[Any, list[httpx.Request]]:
    """The wired app over a usage endpoint answering ``content``, the captured response by default,
    with a credential in the shared home of the temp share; every request the endpoint gets is
    recorded."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=content)

    built = build_controller_app(
        metadata_store=metadata_store,
        config=config,
        settings=settings,
        usage_transport=httpx.MockTransport(handle),
        usage_clock=clock,
    )
    credentials = Path(built.config.storage.home_mount_path) / ".claude" / ".credentials.json"
    credentials.parent.mkdir(parents=True, exist_ok=True)
    credentials.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-x", "expiresAt": 4102444800000}})
    )
    return built, requests


def test_usage_answers_no_reading_yet_before_the_first_poll(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V02: always 200 with the reading; with none, takenAt null and the reason.
    built, requests = _usage_app(config, settings, metadata_store)
    resp = TestClient(built.app).get("/usage", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {
        "takenAt": None,
        "stale": True,
        "staleReason": "no-reading-yet",
        "windows": [],
        "answer": None,
    }
    assert requests == []


def test_usage_answers_the_poll_s_reading_and_never_calls_the_endpoint(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 on the captured response; V06: the route reads what the poll took and calls nothing.
    built, requests = _usage_app(config, settings, metadata_store)
    asyncio.run(built.context.usage.poll_once())
    client = TestClient(built.app)
    for headers in (AUTH, {"Authorization": "Bearer mcp-test-token"}, AUTH):
        resp = client.get("/usage", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "takenAt": "2026-10-26T19:51:20Z",
            "stale": False,
            "staleReason": None,
            "windows": [
                {"window": "five_hour", "share": 0.08, "resetsAt": "2026-10-26T21:00:00Z"},
                {"window": "seven_day", "share": 0.77, "resetsAt": "2026-10-29T10:00:00Z"},
            ],
            "answer": USAGE_ENDPOINT_BODY,
        }
    assert len(requests) == 1


def test_usage_without_a_bearer_is_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    built, _ = _usage_app(config, settings, metadata_store)
    resp = TestClient(built.app).get("/usage")
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_the_lifespan_polls_the_usage_at_start(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: the first poll runs when the controller starts — the next would be 10 minutes on.
    built, requests = _usage_app(config, settings, metadata_store)
    with parked_watch(built.context.watch), TestClient(built.app) as client:
        deadline = time.monotonic() + 5
        while built.context.usage.reading.taken_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        body = client.get("/usage", headers=AUTH).json()
    assert (body["takenAt"], body["stale"]) == ("2026-10-26T19:51:20Z", False)
    assert len(requests) == 1


def test_the_fleet_stream_carries_every_poll_s_usage_reading_as_the_route_answers_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03/V04 at the composed root: a connect is seeded with what `GET /usage` answers now, and each
    # poll after it rides one unidentified frame, again exactly as the route answers — the poll that
    # moves `takenAt` alone, the one that goes stale and the one that is stale for the same reason.
    now = [USAGE_TAKEN_AT]
    built, _requests = _usage_app(config, settings, metadata_store, clock=lambda: now[0])
    usage = built.context.usage
    asyncio.run(usage.poll_once())
    client = TestClient(built.app)
    held = client.get("/usage", headers=AUTH).json()
    assert (held["takenAt"], held["stale"]) == ("2026-10-26T19:51:20Z", False)
    assert held["answer"] == USAGE_ENDPOINT_BODY
    credentials = Path(built.config.storage.home_mount_path) / ".claude" / ".credentials.json"
    polls: list[asyncio.Task[float]] = []

    def poll_again(index: int) -> None:
        now[0] += timedelta(minutes=10)
        if index == 2:
            credentials.unlink()
        polls.append(asyncio.get_running_loop().create_task(usage.poll_once()))

    stream = drive_sse(built.app, "/stream", headers=AUTH, want=4, on_frame=poll_again)
    status, _headers, frames = asyncio.run(asyncio.wait_for(stream, timeout=10))

    assert status == 200
    stale = client.get("/usage", headers=AUTH).json()
    moved = {**held, "takenAt": "2026-10-26T20:01:20Z"}
    assert stale == {**moved, "stale": True, "staleReason": "no-credential"}
    heads, payloads = zip(*(f.split(b"\ndata: ") for f in frames), strict=True)
    assert set(heads) == {b"event: usage"}
    assert [json.loads(payload) for payload in payloads] == [held, moved, stale, stale]


def _usage_body_with(extra: str) -> bytes:
    """The captured response with one more field, ``"extra"``, holding ``extra`` as raw JSON."""
    return f'{json.dumps(USAGE_ENDPOINT_BODY)[:-1]}, "extra": {extra}}}'.encode()


@pytest.mark.parametrize(
    ("content", "sent"),
    [
        (_usage_body_with(r'"\ud800"'), {**USAGE_ENDPOINT_BODY, "extra": "\ufffd"}),
        (_usage_body_with(r'{"\udc00": 1}'), {**USAGE_ENDPOINT_BODY, "extra": {"\ufffd": 1}}),
        (_usage_body_with("[NaN, 1e999]"), {**USAGE_ENDPOINT_BODY, "extra": [None, None]}),
        (_usage_body_with(r'"a\r\n\nb"'), {**USAGE_ENDPOINT_BODY, "extra": "a\r\n\nb"}),
        (_usage_body_with('{"a":' * 300 + "1" + "}" * 300), None),
        (_usage_body_with("[" * 300 + "]" * 300), None),
        (b"[" * 100_000 + b"]" * 100_000, None),
        (b"<html>", None),
    ],
    ids=[
        "surrogate-value",
        "surrogate-key",
        "no-json-number",
        "line-breaks",
        "deep-objects",
        "deep-arrays",
        "unparseable-depth",
        "not-json",
    ],
)
def test_no_usage_answer_breaks_the_route_or_the_stream(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    content: bytes,
    sent: dict[str, Any] | None,
) -> None:
    built, _requests = _usage_app(config, settings, metadata_store, content=content)
    _assert_the_usage_answer_goes_out(built, sent)


@pytest.mark.parametrize("opening", ['{"a":', "["], ids=["objects", "arrays"])
def test_the_deepest_usage_answer_sent_on_is_one_the_route_and_the_stream_can_write(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, opening: str
) -> None:
    # The poll decides alone what can be sent on, so its limit has to be the writers' own.
    closing = {"[": "]"}.get(opening, "}")
    sent = []
    for levels in range(250, 260):
        content = _usage_body_with(opening * levels + "1" + closing * levels)
        built, _requests = _usage_app(config, settings, metadata_store, content=content)
        asyncio.run(built.context.usage.poll_once())
        answer = built.context.usage.reading.answer
        sent.append(answer is not None)
        _assert_the_usage_answer_goes_out(built, answer)
    assert sent == sorted(sent, reverse=True)
    assert set(sent) == {True, False}


def _assert_the_usage_answer_goes_out(built: Any, sent: dict[str, Any] | None) -> None:
    """The route, a connect's seed and the frame of the poll after it all carry ``sent``."""
    usage = built.context.usage
    asyncio.run(usage.poll_once())
    resp = TestClient(built.app).get("/usage", headers=AUTH)
    assert (resp.status_code, resp.json()["answer"]) == (200, sent)
    polls: list[asyncio.Task[float]] = []

    def poll_again(_index: int) -> None:
        polls.append(asyncio.get_running_loop().create_task(usage.poll_once()))

    stream = drive_sse(built.app, "/stream", headers=AUTH, want=2, on_frame=poll_again)
    status, _headers, frames = asyncio.run(asyncio.wait_for(stream, timeout=10))
    assert status == 200
    for frame in frames:
        head, _, payload = frame.partition(b"\ndata: ")
        assert (head, json.loads(payload)) == (b"event: usage", resp.json())
        assert payload.count(b"\n") == 2 and b"\r" not in payload
