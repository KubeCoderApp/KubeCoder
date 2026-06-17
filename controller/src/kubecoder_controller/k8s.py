"""Thin wrapper over the official (sync) ``kubernetes`` client.

The controller orchestrates k8s imperatively — create/get/list/watch/delete on
pods/services/secrets/configmaps in its own namespace, plus cluster-scoped node reads for
the admission gate (D051). It never execs. The sync client's blocking calls are run off
the event loop via ``anyio.to_thread`` at the call sites in the API layer.

Construction is split so tests can inject a fake ``CoreV1Api``: :meth:`connect` loads the
in-cluster (or local) config and builds the real client; the constructor just holds it.
"""

from __future__ import annotations

import logging
from typing import Any

from .constants import MANAGED_SELECTOR

logger = logging.getLogger(__name__)


class K8sClient:
    def __init__(self, namespace: str, core_v1: Any) -> None:
        self.namespace = namespace
        self.core_v1 = core_v1

    @classmethod
    def connect(cls, namespace: str) -> K8sClient:
        """Load in-cluster config (falling back to a local kubeconfig) and build the
        CoreV1Api. Imported lazily so the module is importable without a cluster."""
        from kubernetes import client, config

        try:
            config.load_incluster_config()
            logger.info("loaded in-cluster kube config")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("loaded local kube config")
        return cls(namespace, client.CoreV1Api())

    # --- reads -------------------------------------------------------------------------

    def list_pods(self) -> list[Any]:
        return self.core_v1.list_namespaced_pod(
            self.namespace, label_selector=MANAGED_SELECTOR
        ).items

    def list_services(self) -> list[Any]:
        return self.core_v1.list_namespaced_service(
            self.namespace, label_selector=MANAGED_SELECTOR
        ).items

    def read_node(self, name: str) -> Any:
        return self.core_v1.read_node(name)

    def ping(self) -> None:
        """Cheap reachability check for ``/readyz`` — lists pods with a small limit."""
        self.core_v1.list_namespaced_pod(self.namespace, limit=1)
