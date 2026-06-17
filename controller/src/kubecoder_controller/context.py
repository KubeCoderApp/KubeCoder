"""The wired-together controller runtime: settings + config + the k8s client, the live
cache the watch feeds, and the services the API delegates to. Built once at startup
(main.py) and shared by every request; tests construct it directly with fakes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from .capacity import CapacityService
from .config import ControllerConfig, Settings
from .k8s import K8sClient
from .live import LiveCache
from .metadata import MetadataStore
from .repos import GithubRepoFetcher, RepoService
from .store import EnvironmentStore
from .watch import WatchLoop

GITHUB_TIMEOUT_SECONDS = 15.0


@dataclass
class ControllerContext:
    settings: Settings
    config: ControllerConfig
    k8s: K8sClient
    metadata_store: MetadataStore
    cache: LiveCache
    store: EnvironmentStore
    repo_service: RepoService
    capacity: CapacityService
    watch: WatchLoop
    http_client: httpx.AsyncClient | None = None

    def readiness(self) -> tuple[bool, dict[str, bool]]:
        """``/readyz`` truth: config loaded (always, since we got here), k8s reachable, the
        env cache rebuilt (the watch's initial sync), and the watch threads alive."""
        k8s_ok = True
        try:
            self.k8s.ping()
        except Exception:  # noqa: BLE001 — any failure means "not reachable right now"
            k8s_ok = False
        checks = {
            "config": True,
            "k8s": k8s_ok,
            "cacheSynced": self.watch.synced,
            "watchAlive": self.watch.is_alive(),
        }
        return all(checks.values()), checks


def build_context(
    settings: Settings, config: ControllerConfig, k8s: K8sClient
) -> ControllerContext:
    cache = LiveCache()
    metadata_store = MetadataStore(Path(config.storage.zfs_mount_path))
    store = EnvironmentStore(config, settings, metadata_store, cache)
    http_client = httpx.AsyncClient(
        base_url=config.github.api_base_url, timeout=GITHUB_TIMEOUT_SECONDS
    )
    repo_service = RepoService(
        GithubRepoFetcher(config, settings, http_client), metadata_store
    )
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
        http_client=http_client,
    )
