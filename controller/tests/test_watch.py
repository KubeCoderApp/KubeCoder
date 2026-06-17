from __future__ import annotations

from types import SimpleNamespace

from kubecoder_controller.constants import LABEL_ENV_ID, LABEL_MANAGED_BY, MANAGED_BY
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache
from kubecoder_controller.watch import WatchLoop, env_id_of

from .conftest import FakeCoreV1


def _pod(env_id: str, *, ready: bool = True, phase: str = "Running") -> dict:
    return {
        "metadata": {"labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}},
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "container_statuses": [{"restart_count": 2}],
        },
        "spec": {"node_name": "srvk8s4"},
    }


def _service(env_id: str) -> dict:
    return {
        "metadata": {
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
            "annotations": {"dns.webathome.org/hostname": f"{env_id}.home"},
        },
        "status": {"load_balancer": {"ingress": [{"ip": "10.2.1.9"}]}},
    }


def test_env_id_of_dict_and_object() -> None:
    assert env_id_of(_pod("e1")) == "e1"
    obj = SimpleNamespace(metadata=SimpleNamespace(labels={LABEL_ENV_ID: "e2"}))
    assert env_id_of(obj) == "e2"
    assert env_id_of(SimpleNamespace(metadata=None)) is None


def test_resync_populates_cache() -> None:
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core), cache)
    loop.resync()
    pod = cache.get_pod("e1")
    assert pod is not None and pod.ready and pod.node_name == "srvk8s4" and pod.restart_count == 2
    svc = cache.get_service("e1")
    assert svc is not None and svc.load_balancer_ip == "10.2.1.9" and svc.dns_name == "e1.home"


def test_on_event_updates_and_deletes() -> None:
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1()), cache)

    loop.on_event("pods", {"type": "ADDED", "object": _pod("e1", ready=False, phase="Pending")})
    assert cache.get_pod("e1").ready is False

    loop.on_event("pods", {"type": "MODIFIED", "object": _pod("e1")})
    assert cache.get_pod("e1").ready is True

    loop.on_event("services", {"type": "ADDED", "object": _service("e1")})
    assert cache.get_service("e1").load_balancer_ip == "10.2.1.9"

    loop.on_event("pods", {"type": "DELETED", "object": _pod("e1")})
    assert cache.get_pod("e1") is None
    assert cache.get_service("e1") is not None  # service survives a pod delete (stopped env)


def test_on_event_ignores_unlabelled() -> None:
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1()), cache)
    loop.on_event("pods", {"type": "ADDED", "object": {"metadata": {}}})
    assert cache.env_ids() == set()
