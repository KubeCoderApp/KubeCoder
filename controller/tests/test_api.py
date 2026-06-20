from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import RepoItem
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore

from .conftest import SAMPLE_MANIFEST, FakeCoreV1, make_context, write_env

AUTH = {"Authorization": "Bearer test-token"}


def _client_ctx(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[TestClient, ControllerContext]:
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    return TestClient(create_app(context)), context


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
    assert "netide/Thing" not in {r["repo"] for r in items}

    # An owner-token query matches via the namespace data token; a token absent from every
    # namespace and name matches nothing.
    owner = client.get("/repos?q=netide", headers=AUTH).json()["items"]
    assert {r["repo"] for r in owner} == {"netide/Thing"}
    assert client.get("/repos?q=nonexistent", headers=AUTH).json()["items"] == []

    assert client.get("/repos/recent", headers=AUTH).json()["items"] == []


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


class _BlockingWatch:
    """A Watch stand-in whose stream blocks on the loop's stop event, so the watch threads
    stay alive but never re-freshen the activity clock after start()'s seed."""

    def __init__(self, stop: Any) -> None:
        self._stop = stop

    def stream(self, _list_fn: Any, _namespace: str, **_kwargs: Any):
        self._stop.wait(timeout=5.0)
        return
        yield  # pragma: no cover

    def stop(self) -> None:
        pass


def test_readyz_503_when_watch_stale(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-03 through the HTTP layer: a stale watch flips /readyz to 503 with watchAlive false.
    from kubecoder_controller.watch import STALENESS_DEADLINE_SECONDS

    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    context.watch._watch_factory = lambda: _BlockingWatch(context.watch._stop)
    context.watch.start()
    try:
        app_client = TestClient(create_app(context))
        assert app_client.get("/readyz").status_code == 200  # fresh+alive → ready

        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        resp = app_client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json()["checks"]["watchAlive"] is False
    finally:
        context.watch.stop()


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
    assert {kind for kind, _ in context.k8s.core_v1.deleted} == {
        "pod", "service", "secret", "config_map"
    }


def test_delete_unknown_returns_404(client: TestClient) -> None:
    resp = client.delete("/environments/ghost", headers=AUTH)
    assert resp.status_code == 404
    assert resp.json()["type"] == "not-found"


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
        client.post("/environments/pvginkel-da-abc/sessions/claude/clear", headers=AUTH),
    ):
        assert resp.status_code == 409
        assert resp.json()["type"] == "conflict"


def test_session_routes_require_auth(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client, _ = _client_ctx(config, settings, metadata_store)
    assert client.get("/environments/pvginkel-da-abc/sessions").status_code == 401
