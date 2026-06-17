from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import RepoItem
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import MetadataStore

from .conftest import SAMPLE_MANIFEST, FakeCoreV1, make_context, write_env

AUTH = {"Authorization": "Bearer test-token"}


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
    assert env["endpoints"]["loadBalancerIP"] is None  # no Service in cache yet

    one = client.get("/environments/pvginkel-da-abc", headers=AUTH)
    assert one.status_code == 200 and one.json()["repo"] == "pvginkel/DesignAssistant"


def test_get_unknown_environment_404(client: TestClient) -> None:
    resp = client.get("/environments/ghost", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"
    assert resp.headers["content-type"].startswith("application/problem+json")


def test_filter_environments_by_status(client: TestClient) -> None:
    assert client.get("/environments?status=running", headers=AUTH).json()["items"]
    assert client.get("/environments?status=stopped", headers=AUTH).json()["items"] == []


def test_profiles(client: TestClient) -> None:
    resp = client.get("/profiles", headers=AUTH)
    assert resp.status_code == 200
    profile = resp.json()["items"][0]
    assert profile["name"] == "claude-dev"
    assert profile["defaultMemoryLimit"] == "8Gi"
    assert profile["codeTunnel"]["autoStart"] is True


def test_capacity(client: TestClient) -> None:
    resp = client.get("/capacity", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["node"] == "srvk8s4"
    assert body["allocatableMemory"] == "64Gi"
    assert body["runningTotalMemory"] == "8Gi"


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

    assert client.get("/repos/recent", headers=AUTH).json()["items"] == []


def test_readyz_not_ready_without_watch(client: TestClient) -> None:
    resp = client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["checks"]["cacheSynced"] is False
