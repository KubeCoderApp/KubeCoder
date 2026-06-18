"""Live k8s state — the in-memory cache the watch feeds, and the normalised snapshots it
holds.

The watch (D002) is the *only* source of pod/env runtime state. Rather than keep raw
``V1Pod``/``V1Service`` objects around, it extracts the few fields the ``Environment``
projection needs into small dataclasses (:class:`LivePod`, :class:`LiveService`). This
keeps the store + status derivation testable without importing the k8s client and without
constructing model objects.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class LivePod:
    phase: str  # k8s pod phase (Pending/Running/Succeeded/Failed/Unknown)
    ready: bool  # the pod Ready condition (AND of all containers)
    node_name: str | None = None
    started_at: datetime | None = None
    restart_count: int = 0
    deleting: bool = False  # deletion_timestamp set → terminating
    pod_ip: str | None = None  # in-cluster IP the controller reaches the worker on (R14)


@dataclass(frozen=True)
class LiveService:
    load_balancer_ip: str | None = None  # metallb-assigned, held for the env's lifetime
    dns_name: str | None = None  # dns.webathome.org/hostname annotation, if present


def _get(obj: Any, *path: str) -> Any:
    """Walk attribute/key ``path`` on a k8s model object *or* a plain dict, tolerating
    missing links (returns None)."""
    cur = obj
    for key in path:
        if cur is None:
            return None
        cur = cur.get(key) if isinstance(cur, dict) else getattr(cur, key, None)
    return cur


def live_pod_from_obj(obj: Any) -> LivePod:
    conditions = _get(obj, "status", "conditions") or []
    ready = any(
        (_get(c, "type") == "Ready" and _get(c, "status") == "True") for c in conditions
    )
    container_statuses = _get(obj, "status", "container_statuses") or []
    restart_count = sum(int(_get(cs, "restart_count") or 0) for cs in container_statuses)
    return LivePod(
        phase=_get(obj, "status", "phase") or "Unknown",
        ready=ready,
        node_name=_get(obj, "spec", "node_name"),
        started_at=_get(obj, "status", "start_time"),
        restart_count=restart_count,
        deleting=_get(obj, "metadata", "deletion_timestamp") is not None,
        pod_ip=_get(obj, "status", "pod_ip"),
    )


def live_service_from_obj(obj: Any) -> LiveService:
    ingress = _get(obj, "status", "load_balancer", "ingress") or []
    ip = _get(ingress[0], "ip") if ingress else None
    annotations = _get(obj, "metadata", "annotations") or {}
    dns_name = annotations.get("dns.webathome.org/hostname")
    return LiveService(load_balancer_ip=ip, dns_name=dns_name)


class LiveCache:
    """Thread-safe map of env-id → latest pod/service snapshot, keyed independently (a
    stopped env keeps its Service but loses its Pod)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pods: dict[str, LivePod] = {}
        self._services: dict[str, LiveService] = {}

    def set_pod(self, env_id: str, pod: LivePod | None) -> None:
        with self._lock:
            if pod is None:
                self._pods.pop(env_id, None)
            else:
                self._pods[env_id] = pod

    def set_service(self, env_id: str, service: LiveService | None) -> None:
        with self._lock:
            if service is None:
                self._services.pop(env_id, None)
            else:
                self._services[env_id] = service

    def replace_pods(self, pods: dict[str, LivePod]) -> None:
        with self._lock:
            self._pods = dict(pods)

    def replace_services(self, services: dict[str, LiveService]) -> None:
        with self._lock:
            self._services = dict(services)

    def get_pod(self, env_id: str) -> LivePod | None:
        with self._lock:
            return self._pods.get(env_id)

    def get_service(self, env_id: str) -> LiveService | None:
        with self._lock:
            return self._services.get(env_id)

    def env_ids(self) -> set[str]:
        with self._lock:
            return set(self._pods) | set(self._services)

    def running_env_ids(self) -> set[str]:
        """Env-ids that currently have a pod (used by the admission gate's running set)."""
        with self._lock:
            return set(self._pods)
