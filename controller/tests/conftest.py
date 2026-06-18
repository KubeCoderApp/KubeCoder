"""Shared fixtures + builders for the controller tests.

Everything here lets a test stand up a realistic controller runtime — config, a temp ZFS
share with env folders, a fake k8s client, a fake repo fetcher — without a cluster or the
network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from kubecoder_contracts import RepoItem
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache
from kubecoder_controller.metadata import EnvOp, MetadataStore, new_metadata
from kubecoder_controller.repos import RepoService
from kubecoder_controller.store import EnvironmentStore
from kubecoder_controller.watch import WatchLoop

SAMPLE_CONFIG: dict[str, Any] = {
    "defaultProfile": "claude-dev",
    "profiles": {
        "claude-dev": {
            "mainContainer": {
                "name": "dev",
                "image": "registry:5000/kube-coder-dev:latest",
                "resources": {"limits": {"memory": "8Gi"}, "requests": {"memory": "8Gi"}},
            },
            "capabilities": ["claude-code", "code-tunnel"],
            "codeTunnel": {"autoStart": True},
        }
    },
    "services": {
        "postgres": {
            "container": {
                "name": "postgres",
                "image": "registry:5000/postgres:16",
                "resources": {"limits": {"memory": "1Gi"}},
            },
            "subfolder": "postgres",
            "ports": [{"port": 5432, "type": "other"}],
        },
        "minio": {
            "container": {
                "name": "minio",
                "image": "registry:5000/minio:latest",
                "resources": {"limits": {"memory": "512Mi"}},
            },
            "subfolder": "minio",
            "ports": [{"port": 9000, "type": "http"}],
        },
    },
    "secretCatalog": ["openai-api-key", "github-ro", "github-rw"],
    "whitelist": [
        {"namespace": "pvginkel", "kind": "user"},
        {"namespace": "netide", "kind": "org"},
    ],
    "placement": {
        "nodeAffinity": [
            {"key": "homelab.local/storage", "value": "zpool5"},
            {"key": "homelab.local/performance", "value": "high"},
        ],
        "tolerations": [
            {
                "key": "homelab.local/performance",
                "operator": "Equal",
                "value": "high",
                "effect": "NoSchedule",
            }
        ],
    },
    "storage": {
        "zfsMountPath": "/zfs",
        "zfsHostPath": "/zpool-dev",
        "cephfsMountPath": "/cephfs",
    },
    "github": {"apiBaseUrl": "https://api.github.com"},
    "images": {"worker": "registry:5000/kubecoder-worker:latest"},
    "nodes": {"srvk8s4": {"maxEnvironments": 2}},
}

# A node carrying the placement labels env pods select on (zpool topology).
PLACEMENT_NODE_LABELS = {"homelab.local/storage": "zpool5", "homelab.local/performance": "high"}

SAMPLE_MANIFEST = {
    "profile": "claude-dev",
    "ref": "develop",
    "cwd": "DesignAssistant",
    "capabilities": {"github": "rw"},
    "services": [{"use": "minio", "expose": [9000]}, "postgres"],
    "secrets": {"OPENAI_API_KEY": "openai-api-key"},
    "ports": [{"name": "web", "port": 5000, "type": "http"}],
}


@pytest.fixture
def config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        config_path=tmp_path / "controller.yaml",
        namespace="kubecoder-prd",
        node_name="srvk8s4",
        api_token="test-token",
        github_token="gh-token",
        catalog_secret_name="kubecoder-secret-catalog",
    )


@pytest.fixture
def metadata_store(tmp_path: Path) -> MetadataStore:
    return MetadataStore(tmp_path / "zfs")


def write_env(
    store: MetadataStore,
    env_id: str,
    repo: str,
    *,
    op: EnvOp = EnvOp.create,
    manifest: dict[str, Any] | None = None,
    worker_status: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> None:
    """Materialise a full env folder on the share: metadata.json + the on-disk manifest in
    the primary repo checkout + (optionally) the worker status file."""
    meta = new_metadata(env_id, repo, op)
    if created_at is not None:
        meta = meta.model_copy(update={"created_at": created_at})
    store.write(meta)
    if manifest is not None:
        repo_name = repo.split("/")[-1]
        manifest_path = store.env_dir(env_id) / "work" / repo_name / ".kubecoder" / "config.yaml"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    if worker_status is not None:
        ws_path = store.env_dir(env_id) / "work" / ".kubecoder" / "worker-status.json"
        ws_path.parent.mkdir(parents=True, exist_ok=True)
        ws_path.write_text(json.dumps(worker_status), encoding="utf-8")


class FakeCoreV1:
    """A minimal stand-in for ``CoreV1Api`` — enough for the read paths the tests exercise."""

    def __init__(
        self,
        pods: list[Any] | None = None,
        services: list[Any] | None = None,
        node: Any | None = None,
        nodes: list[Any] | None = None,
    ) -> None:
        self.pods = pods or []
        self.services = services or []
        self.node = node
        self.nodes = nodes if nodes is not None else [self._default_node()]

    @staticmethod
    def _default_node(name: str = "srvk8s4", memory: str = "9Gi") -> Any:
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, labels=dict(PLACEMENT_NODE_LABELS)),
            status=SimpleNamespace(allocatable={"memory": memory}),
        )

    def list_namespaced_pod(self, _ns: str, **_kw: Any) -> Any:
        return SimpleNamespace(items=self.pods)

    def list_namespaced_service(self, _ns: str, **_kw: Any) -> Any:
        return SimpleNamespace(items=self.services)

    def list_node(self, **_kw: Any) -> Any:
        return SimpleNamespace(items=self.nodes)

    def read_node(self, _name: str) -> Any:
        if self.node is None:
            return SimpleNamespace(status=SimpleNamespace(allocatable={"memory": "64Gi"}))
        return self.node


class FakeRepoFetcher:
    def __init__(self, items: list[RepoItem]) -> None:
        self._items = items

    async def fetch_all(self) -> list[RepoItem]:
        return list(self._items)


def make_context(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    core_v1: FakeCoreV1 | None = None,
    repo_items: list[RepoItem] | None = None,
) -> ControllerContext:
    from kubecoder_controller.capacity import CapacityService

    k8s = K8sClient(settings.namespace, core_v1 or FakeCoreV1())
    cache = LiveCache()
    store = EnvironmentStore(config, settings, metadata_store, cache)
    repo_service = RepoService(FakeRepoFetcher(repo_items or []), metadata_store)
    capacity = CapacityService(config, settings, store, k8s)
    watch = WatchLoop(k8s, cache)
    return ControllerContext(
        settings=settings,
        config=config,
        k8s=k8s,
        metadata_store=metadata_store,
        cache=cache,
        store=store,
        repo_service=repo_service,
        capacity=capacity,
        watch=watch,
        http_client=None,
    )


def now() -> datetime:
    return datetime.now(UTC)
