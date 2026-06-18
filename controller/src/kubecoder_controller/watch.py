"""The k8s watch loop — the single source of live pod/env state (D002).

A daemon thread per watched resource (pods, services) runs ``list`` → ``watch`` → relist,
feeding normalised snapshots into the :class:`~kubecoder_controller.live.LiveCache`. An
initial synchronous resync warms the cache before ``/readyz`` flips ready; thereafter the
streams keep it current. A dropped/expired stream (410 Gone, network blip) is retried with
a fresh list, so the cache self-heals.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from .constants import LABEL_ENV_ID, MANAGED_SELECTOR
from .k8s import K8sClient
from .live import LiveCache, LivePod, LiveService, live_pod_from_obj, live_service_from_obj

logger = logging.getLogger(__name__)

WATCH_TIMEOUT_SECONDS = 300
RETRY_BACKOFF_SECONDS = 2.0


def env_id_of(obj: Any) -> str | None:
    meta = obj.get("metadata") if isinstance(obj, dict) else getattr(obj, "metadata", None)
    labels = (
        (meta.get("labels") if isinstance(meta, dict) else getattr(meta, "labels", None)) or {}
    )
    return labels.get(LABEL_ENV_ID)


class WatchLoop:
    def __init__(
        self,
        client: K8sClient,
        cache: LiveCache,
        on_change: Callable[[str], None] | None = None,
        on_synced: Callable[[], None] | None = None,
    ) -> None:
        self._client = client
        self._cache = cache
        # Called with an env-id after each cache update so the event reconciler can emit on a
        # status transition (3c); and once after the initial resync to baseline statuses
        # *without* emitting (so a controller restart doesn't re-announce running envs).
        self._on_change = on_change
        self._on_synced = on_synced
        self._synced = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # --- lifecycle ---------------------------------------------------------------------

    def resync(self) -> None:
        """List pods + services once and replace the cache wholesale (initial warm-up and
        post-drop reconciliation)."""
        pods: dict[str, LivePod] = {}
        for pod in self._client.list_pods():
            env_id = env_id_of(pod)
            if env_id:
                pods[env_id] = live_pod_from_obj(pod)
        services: dict[str, LiveService] = {}
        for svc in self._client.list_services():
            env_id = env_id_of(svc)
            if env_id:
                services[env_id] = live_service_from_obj(svc)
        self._cache.replace_pods(pods)
        self._cache.replace_services(services)

    def start(self) -> None:
        """Warm the cache synchronously, then start the per-resource watch threads."""
        self.resync()
        if self._on_synced is not None:
            self._on_synced()
        self._synced.set()
        self._threads = [
            threading.Thread(target=self._run, args=("pods",), name="watch-pods", daemon=True),
            threading.Thread(
                target=self._run, args=("services",), name="watch-services", daemon=True
            ),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()

    # --- readiness ---------------------------------------------------------------------

    @property
    def synced(self) -> bool:
        return self._synced.is_set()

    def is_alive(self) -> bool:
        """Ready iff the initial sync completed and every watch thread is still running."""
        return self._synced.is_set() and all(t.is_alive() for t in self._threads)

    # --- event handling ----------------------------------------------------------------

    def on_event(self, kind: str, event: dict[str, Any]) -> None:
        obj = event.get("object")
        env_id = env_id_of(obj)
        if not env_id:
            return
        deleted = event.get("type") == "DELETED"
        if kind == "pods":
            self._cache.set_pod(env_id, None if deleted else live_pod_from_obj(obj))
        else:
            self._cache.set_service(env_id, None if deleted else live_service_from_obj(obj))
        if self._on_change is not None:
            self._on_change(env_id)

    def _run(self, kind: str) -> None:
        from kubernetes import watch as k8s_watch

        list_fn = (
            self._client.core_v1.list_namespaced_pod
            if kind == "pods"
            else self._client.core_v1.list_namespaced_service
        )
        while not self._stop.is_set():
            watcher = k8s_watch.Watch()
            try:
                for event in watcher.stream(
                    list_fn,
                    self._client.namespace,
                    label_selector=MANAGED_SELECTOR,
                    timeout_seconds=WATCH_TIMEOUT_SECONDS,
                ):
                    if self._stop.is_set():
                        break
                    self.on_event(kind, event)
            except Exception:  # noqa: BLE001 — never let the watch thread die; relist + retry
                logger.exception("%s watch stream error; resyncing", kind)
                time.sleep(RETRY_BACKOFF_SECONDS)
                try:
                    self.resync()
                    # Catch up on any transitions missed during the gap.
                    if self._on_change is not None:
                        for env_id in self._cache.env_ids():
                            self._on_change(env_id)
                except Exception:  # noqa: BLE001
                    logger.exception("%s resync after watch error failed", kind)
            finally:
                watcher.stop()
