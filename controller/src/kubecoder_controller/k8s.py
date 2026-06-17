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
import os
from typing import Any

from .constants import MANAGED_SELECTOR

logger = logging.getLogger(__name__)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


class K8sClient:
    def __init__(self, namespace: str, core_v1: Any) -> None:
        self.namespace = namespace
        self.core_v1 = core_v1

    @classmethod
    def connect(cls, namespace: str) -> K8sClient:
        """Load in-cluster config (falling back to a local kubeconfig) and build the
        CoreV1Api. Imported lazily so the module is importable without a cluster."""
        import urllib3
        from kubernetes import client, config

        try:
            config.load_incluster_config()
            logger.info("loaded in-cluster kube config")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("loaded local kube config")

        cfg = client.Configuration.get_default_copy()
        # microk8s' API-server CA cert carries no keyUsage extension, which the stricter
        # X.509 verification in the runtime's Python (3.14) rejects ("CA cert does not
        # include key usage extension"). The API server is on the trusted pod network and
        # the ServiceAccount bearer token authenticates the client, so skip server-cert
        # verification in-cluster. Set KUBECODER_K8S_VERIFY_SSL=true to re-enable it.
        if not _truthy(os.environ.get("KUBECODER_K8S_VERIFY_SSL")):
            cfg.verify_ssl = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            logger.warning("k8s server-cert verification disabled (in-cluster, token-authed)")
        return cls(namespace, client.CoreV1Api(client.ApiClient(cfg)))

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
