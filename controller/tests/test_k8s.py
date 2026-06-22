"""K8sClient.create_pod retry behaviour (slice 006 LV-01, #67).

The full-sync restart deletes the pod then immediately recreates it; the old pod is still
Terminating, so the create raises a 409 whose body says the object "is being deleted". These
tests drive that seam directly: the happy path takes no extra read, the "being deleted" 409
polls until the pod clears then recreates, a plain 409 / other status re-raises, and a
genuinely stuck delete re-raises the original 409 after the 60s cap (with the clock + sleep
seams making it instant + deterministic).
"""

from __future__ import annotations

from typing import Any

import pytest

from kubecoder_controller import naming
from kubecoder_controller.constants import front_service_labels
from kubecoder_controller.k8s import POD_DELETE_WAIT_SECONDS, K8sClient

from .conftest import FakeCoreV1

POD = {"metadata": {"name": "env-pod"}}


def _api_exception(status: int, *, body: str | None = None) -> Exception:
    from kubernetes.client.rest import ApiException

    exc = ApiException(status=status, reason="fake")
    if body is not None:
        exc.body = body
    return exc


def test_create_pod_happy_path_takes_no_extra_read() -> None:
    reads: list[str] = []

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            return body

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            reads.append(name)
            raise AssertionError("happy path must not poll")

    K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)
    assert reads == []  # first-attempt success → zero get_pod calls


def test_create_pod_retries_when_old_pod_is_terminating() -> None:
    state: dict[str, Any] = {"creates": 0, "reads": 0, "recreate_body": None}
    pods: dict[str, Any] = {}

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            state["creates"] += 1
            if state["creates"] == 1:  # old pod still Terminating
                raise _api_exception(
                    409, body='object is being deleted: pods "env-pod" already exists'
                )
            state["recreate_body"] = body  # capture the body the successful recreate received
            pods[body["metadata"]["name"]] = body  # the fake now holds the recreated pod
            return body

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            state["reads"] += 1
            if state["reads"] < 2:  # present for one poll, then gone (404)
                return POD
            raise _api_exception(404)

    result = K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)
    assert result is None  # create_pod returns nothing on success after the poll loop
    assert state["creates"] == 2  # initial 409 then a successful recreate
    assert state["reads"] == 2  # polled until the pod was gone
    assert state["recreate_body"] is POD  # the recreate reused the original pod body
    assert "env-pod" in pods  # the fake actually holds the recreated pod


def test_create_pod_plain_already_exists_is_a_no_op() -> None:
    # TS-04-01 (slice 023, D7): a plain AlreadyExists 409 (the pod genuinely exists and is not
    # terminating) is a success no-op — no poll, no replace, no exception. The existing pod is
    # left in place (the create is never re-attempted, so the body is not written).
    state = {"creates": 0}

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            state["creates"] += 1
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            raise AssertionError("a plain AlreadyExists 409 must not poll")

    K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)  # does not raise
    assert state["creates"] == 1  # one attempt; the no-op never re-creates


def test_create_pod_reraises_non_409() -> None:
    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            raise _api_exception(500, body="boom")

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            raise AssertionError("a non-409 must not poll")

    with pytest.raises(Exception) as exc:
        K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)
    assert exc.value.status == 500


def test_create_pod_reraises_original_409_on_timeout() -> None:
    # A genuinely stuck delete: the pod never clears. The clock seam jumps past the 60s cap so
    # the retry gives up and re-raises the original "being deleted" 409 (→ _bring_up → error).
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            raise _api_exception(
                409, body='object is being deleted: pods "env-pod" already exists'
            )

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            return POD  # always present (stuck Terminating)

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)
    with pytest.raises(Exception) as exc:
        client.create_pod(POD)
    assert exc.value.status == 409
    assert "being deleted" in (exc.value.body or "")


# --- create_pod idempotency through the shared FakeCoreV1 (slice 023, D7) --------------


def test_create_pod_no_op_against_existing_pod_via_fake() -> None:
    # TS-04-01: FakeCoreV1 already holding a same-named non-terminating pod → AlreadyExists no-op
    # leaves the existing pod in place (its body is not replaced by the new one).
    core = FakeCoreV1()
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}, "marker": "original"}
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    assert core.pods_named["env-pod"]["marker"] == "original"  # not replaced


def test_create_pod_terminating_retry_via_fake() -> None:
    # TS-04-02: FakeCoreV1 in linger-delete mode (same-named pod still Terminating) still runs the
    # #67 wait-retry and recreates after the pod clears (preserved behaviour).
    core = FakeCoreV1(linger_delete_polls=1)
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    core.delete_namespaced_pod("env-pod", "ns")  # marks it Terminating for one read poll
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    client.create_pod({"metadata": {"name": "env-pod"}, "marker": "recreated"})

    assert core.pods_named["env-pod"]["marker"] == "recreated"  # recreated after it cleared


def test_create_pod_happy_path_via_fake() -> None:
    # TS-04-03: no same-named pod → created on the happy path.
    core = FakeCoreV1()
    client = K8sClient("ns", core, None, sleep=lambda _s: None)
    client.create_pod({"metadata": {"name": "env-pod"}})
    assert "env-pod" in core.pods_named


# --- create_service reconcile-in-place (slice 023, D8) ---------------------------------

SVC_NEW = {
    "metadata": {"name": "env-svc"},
    "spec": {
        "type": "LoadBalancer",
        "ports": [{"name": "web", "port": 5000, "targetPort": 5000, "protocol": "TCP"}],
    },
}


def test_create_service_creates_when_absent() -> None:
    # TS-05-01: no Service for the env → created.
    core = FakeCoreV1()
    K8sClient("ns", core, None).create_service(SVC_NEW)
    assert core.services_named["env-svc"]["spec"]["ports"][0]["port"] == 5000


def test_create_service_reconciles_ports_preserving_identity() -> None:
    # TS-05-02: an existing Service with an allocated clusterIP + LB ingress and OLD ports →
    # reconcile updates spec.ports to the composed set while preserving the clusterIP + LB IP
    # (no delete-and-recreate).
    core = FakeCoreV1()
    core.services_named["env-svc"] = {
        "metadata": {"name": "env-svc"},
        "spec": {
            "type": "LoadBalancer",
            "clusterIP": "10.96.0.7",
            "clusterIPs": ["10.96.0.7"],
            "ports": [{"name": "old", "port": 1234, "targetPort": 1234, "protocol": "TCP"}],
        },
        "status": {"loadBalancer": {"ingress": [{"ip": "10.2.1.42"}]}},
    }

    composed = {
        "metadata": {"name": "env-svc"},
        "spec": {
            "type": "LoadBalancer",
            "ports": [
                {"name": "web", "port": 5000, "targetPort": 5000, "protocol": "TCP"},
                {"name": "api", "port": 8080, "targetPort": 8080, "protocol": "TCP"},
            ],
        },
    }
    K8sClient("ns", core, None).create_service(composed)

    reconciled = core.services_named["env-svc"]
    assert [p["port"] for p in reconciled["spec"]["ports"]] == [5000, 8080]  # composed set
    assert reconciled["spec"]["clusterIP"] == "10.96.0.7"  # allocated identity preserved
    assert reconciled["spec"]["clusterIPs"] == ["10.96.0.7"]
    assert reconciled["status"]["loadBalancer"]["ingress"][0]["ip"] == "10.2.1.42"
    assert ("service", "env-svc") not in core.deleted  # no delete-and-recreate


# --- per-env exec RBAC (D077): apply/delete via the existing create-or-replace / tolerant -----
# delete helpers ----------------------------------------------------------------------------

SA = {"metadata": {"name": "kc-env-x"}}
ROLE = {"metadata": {"name": "kc-env-x"}}
ROLE_BINDING = {"metadata": {"name": "kc-env-x"}}


class _CreateReplaceRecorder:
    """Records create/replace calls and raises an AlreadyExists 409 once the object exists, so
    the K8sClient's create-or-replace (409 -> replace) path is exercised end-to-end."""

    def __init__(self) -> None:
        self.objects: dict[str, Any] = {}
        self.creates: list[str] = []
        self.replaces: list[str] = []

    def create(self, _ns: str, body: Any) -> Any:
        name = body["metadata"]["name"]
        self.creates.append(name)
        if name in self.objects:
            raise _api_exception(409, body="already exists")
        self.objects[name] = body
        return body

    def replace(self, name: str, _ns: str, body: Any) -> Any:
        self.replaces.append(name)
        self.objects[name] = body
        return body


def test_apply_service_account_create_then_replace() -> None:
    rec = _CreateReplaceRecorder()

    class Core:
        create_namespaced_service_account = rec.create
        replace_namespaced_service_account = rec.replace

    client = K8sClient("ns", Core(), None)
    client.apply_service_account(SA)
    client.apply_service_account(SA)  # the 409 on the second create -> replace in place

    assert rec.creates == ["kc-env-x", "kc-env-x"]
    assert rec.replaces == ["kc-env-x"]


def test_apply_role_and_role_binding_create_then_replace() -> None:
    role_rec = _CreateReplaceRecorder()
    rb_rec = _CreateReplaceRecorder()

    class Rbac:
        create_namespaced_role = role_rec.create
        replace_namespaced_role = role_rec.replace
        create_namespaced_role_binding = rb_rec.create
        replace_namespaced_role_binding = rb_rec.replace

    client = K8sClient("ns", object(), Rbac())
    client.apply_role(ROLE)
    client.apply_role(ROLE)
    client.apply_role_binding(ROLE_BINDING)
    client.apply_role_binding(ROLE_BINDING)

    assert role_rec.creates == ["kc-env-x", "kc-env-x"] and role_rec.replaces == ["kc-env-x"]
    assert rb_rec.creates == ["kc-env-x", "kc-env-x"] and rb_rec.replaces == ["kc-env-x"]


def test_delete_rbac_404_tolerant() -> None:
    deletes: list[str] = []

    def delete_404(name: str, _ns: str) -> Any:
        deletes.append(name)
        raise _api_exception(404)

    class Core:
        delete_namespaced_service_account = staticmethod(delete_404)

    class Rbac:
        delete_namespaced_role = staticmethod(delete_404)
        delete_namespaced_role_binding = staticmethod(delete_404)

    client = K8sClient("ns", Core(), Rbac())
    # None of these raise despite the fake always 404-ing.
    client.delete_role_binding("kc-env-x")
    client.delete_role("kc-env-x")
    client.delete_service_account("kc-env-x")
    assert deletes == ["kc-env-x", "kc-env-x", "kc-env-x"]


def test_connect_builds_rbac_client(monkeypatch: pytest.MonkeyPatch) -> None:
    # connect() builds both CoreV1 and the RBAC client from one ApiClient. A full live call needs
    # a cluster (LV-01); here we monkeypatch kubernetes.client/config and assert both attributes
    # are constructed from the same ApiClient instance.
    import sys
    import types

    api_clients: list[Any] = []

    class FakeApiClient:
        def __init__(self, _cfg: Any) -> None:
            api_clients.append(self)

    class FakeCoreV1Api:
        def __init__(self, api_client: Any) -> None:
            self.api_client = api_client

    class FakeRbacApi:
        def __init__(self, api_client: Any) -> None:
            self.api_client = api_client

    class FakeConfiguration:
        verify_ssl = True

        @staticmethod
        def get_default_copy() -> Any:
            return FakeConfiguration()

    class ConfigException(Exception):
        pass

    fake_client = types.SimpleNamespace(
        ApiClient=FakeApiClient,
        CoreV1Api=FakeCoreV1Api,
        RbacAuthorizationV1Api=FakeRbacApi,
        Configuration=FakeConfiguration,
    )
    fake_config = types.SimpleNamespace(
        load_incluster_config=lambda: None,
        load_kube_config=lambda: None,
        ConfigException=ConfigException,
    )
    fake_kubernetes = types.SimpleNamespace(client=fake_client, config=fake_config)
    monkeypatch.setitem(sys.modules, "kubernetes", fake_kubernetes)

    client = K8sClient.connect("ns")

    assert isinstance(client.core_v1, FakeCoreV1Api)
    assert isinstance(client.rbac_v1, FakeRbacApi)
    # both built from the SAME ApiClient
    assert len(api_clients) == 1
    assert client.core_v1.api_client is client.rbac_v1.api_client is api_clients[0]


# --- front-Service set reconcile (slice 026, D086; TS-04) -------------------------------

ENV_A = "env-aaa111"


def _front_body(env_id: str, port_name: str, port: int) -> dict[str, Any]:
    """A composed front-Service body, mirroring PodComposer._front_services (slice 026)."""
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": naming.front_service_name(env_id, port_name),
            "namespace": "ns",
            "labels": front_service_labels(env_id, port_name),
            "annotations": {
                "nginx.webathome.org/server-name": naming.offload_host(env_id, port_name),
                "nginx.webathome.org/enable-ssl": "yes",
                "nginx.webathome.org/target-port": str(port),
            },
        },
        "spec": {
            "type": "ClusterIP",
            "selector": {"homelab.local/env-id": env_id},
            "ports": [{"name": "http", "port": port, "targetPort": port, "protocol": "TCP"}],
        },
    }


def test_reconcile_front_services_creates_from_empty() -> None:
    # TS-04-01: no existing front Services → both created; list_front_services returns exactly two.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    svc_a = _front_body(ENV_A, "web", 5000)
    svc_b = _front_body(ENV_A, "api", 8080)

    k8s.reconcile_front_services(ENV_A, [svc_a, svc_b])

    listed = {s["metadata"]["name"] for s in k8s.list_front_services(ENV_A)}
    assert listed == {svc_a["metadata"]["name"], svc_b["metadata"]["name"]}
    # No delete happened on a from-empty create.
    assert core.deleted == []


def test_reconcile_front_services_updates_in_place_preserving_clusterip() -> None:
    # TS-04-02: an existing front Service with an allocated clusterIP and a changed target-port
    # is REPLACED in place (annotations + spec.ports updated, clusterIP preserved), not
    # deleted-and-recreated.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    name = naming.front_service_name(ENV_A, "web")
    # Seed an existing front Service carrying an allocated clusterIP (as k8s would after create).
    existing = _front_body(ENV_A, "web", 5000)
    existing["spec"]["clusterIP"] = "10.96.0.5"
    core.services_named[name] = existing

    changed = _front_body(ENV_A, "web", 9090)  # same object name, changed target-port
    k8s.reconcile_front_services(ENV_A, [changed])

    stored = core.services_named[name]
    assert stored["metadata"]["annotations"]["nginx.webathome.org/target-port"] == "9090"
    assert stored["spec"]["ports"][0]["port"] == 9090
    assert stored["spec"]["clusterIP"] == "10.96.0.5"  # preserved (not copied from the body)
    assert ("service", name) not in core.deleted  # not delete-and-recreate


def test_reconcile_front_services_deletes_removed_and_then_all() -> None:
    # TS-04-03: A and B exist; reconcile to [A] deletes B (keeps A); reconcile to [] deletes A.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    svc_a = _front_body(ENV_A, "web", 5000)
    svc_b = _front_body(ENV_A, "api", 8080)
    k8s.reconcile_front_services(ENV_A, [svc_a, svc_b])

    k8s.reconcile_front_services(ENV_A, [svc_a])
    listed = {s["metadata"]["name"] for s in k8s.list_front_services(ENV_A)}
    assert listed == {svc_a["metadata"]["name"]}
    assert ("service", svc_b["metadata"]["name"]) in core.deleted

    k8s.reconcile_front_services(ENV_A, [])  # desired=[] deletes all
    assert k8s.list_front_services(ENV_A) == []
    assert ("service", svc_a["metadata"]["name"]) in core.deleted


def test_list_front_services_scoped_to_env_and_marker() -> None:
    # The list selector is doubly-scoped: it never returns the main Service (no marker) nor a
    # peer env's front Service.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    # main Service for ENV_A: env-id label but NO marker.
    core.services_named[ENV_A] = {
        "metadata": {"name": ENV_A, "labels": {"homelab.local/env-id": ENV_A,
                                               "app.kubernetes.io/managed-by": "kubecoder"}},
        "spec": {"type": "LoadBalancer"},
    }
    front_a = _front_body(ENV_A, "web", 5000)
    front_b = _front_body("env-bbb222", "web", 5000)  # a peer env's front Service
    core.services_named[front_a["metadata"]["name"]] = front_a
    core.services_named[front_b["metadata"]["name"]] = front_b

    listed = {s["metadata"]["name"] for s in k8s.list_front_services(ENV_A)}
    assert listed == {front_a["metadata"]["name"]}  # only ENV_A's front Service


def test_delete_front_services_removes_all_by_marker() -> None:
    # Teardown deletes every front Service of an env by marker (CT-06), 404-tolerant.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    k8s.reconcile_front_services(ENV_A, [_front_body(ENV_A, "web", 5000),
                                         _front_body(ENV_A, "api", 8080)])
    k8s.delete_front_services(ENV_A)
    assert k8s.list_front_services(ENV_A) == []
