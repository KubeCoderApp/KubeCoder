"""Thin wrapper over the official (sync) ``kubernetes`` client.

The controller orchestrates k8s imperatively — create/get/list/watch/delete on
pods/services/secrets/configmaps in its own namespace, cluster-scoped node reads for the
admission gate (D051), and two reads against the aggregated ``metrics.k8s.io`` API for the
capacity view's real memory usage (slice 086). It never execs. The sync client's blocking
calls are run off the event loop via ``anyio.to_thread`` at the call sites in the API layer.

Construction is split so tests can inject fakes: :meth:`connect` loads the in-cluster (or
local) config and builds the real clients; the constructor just holds them.

**Every mutating operation leaves exactly one log line** — kind, object name, outcome, from one
settled vocabulary (:func:`_log_mutation`) — plus the handful of **reads whose result changes the
branch taken** (``create_pod``'s existing-pod classify, ``wait_for_pod_gone``'s poll,
``wait_for_service_address``'s; the two confirming reads live at their own call sites,
``pod_alive.py`` / ``departure.py``). Routine reads stay silent — except the tolerant metrics reads,
which follow the opposite rule and log on **failure**, not on a branch, because a failure is the
whole of what they report to their caller.
Because this module is the only place that touches the ``kubernetes`` client, nothing
can mutate the cluster unlogged — which is what lets the log answer *"did the controller delete that
pod?"* after an incident (slice 082; ``docs/kubernetes/imperative-client.md``).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from .constants import MANAGED_SELECTOR, front_service_selector
from .live import PodLiveness, live_service_from_obj, pod_liveness_from_obj
from .quantity import parse_quantity

logger = logging.getLogger(__name__)

# A same-named pod still Terminating makes create_namespaced_pod fail with a 409 whose body
# says the object "is being deleted". We poll until it clears, capped at this many seconds, so
# the stop→start restart (the only back-to-back caller) recreates cleanly instead of
# landing the env in ``error`` (slice 006 LV-01, #67).
POD_DELETE_WAIT_SECONDS = 60.0
POD_DELETE_POLL_SECONDS = 0.5

# How long a bring-up waits for the load balancer to give a new Service its address. One that has an
# address to give does so within a second or so; one that has none costs the env this wait on every
# start, and the env then starts without.
SERVICE_ADDRESS_WAIT_SECONDS = 10.0
SERVICE_ADDRESS_POLL_SECONDS = 0.25

# The deployment's opt-out from verifying the Kubernetes API server's certificate, rendered by the
# chart from ``controller.verifyApiCertificate``.
K8S_VERIFY_SSL_ENV = "KUBECODER_K8S_VERIFY_SSL"

# Per-call request deadline on every imperative call (#85). Without it a wedged
# TCP connection to the API server blocks its anyio thread-pool slot forever, so a full
# API-server outage burns every slot with no fail-fast. ``_request_timeout`` is the generic kwarg
# every generated ``kubernetes`` client method accepts (the watch already passes it). Mirrors the
# watch's ``WATCH_TIMEOUT_SECONDS``/``WATCH_REQUEST_TIMEOUT_SECONDS`` constants, but these are
# short request/response operations (normally sub-second), not the watch's long-poll stream — so
# 30s is comfortably *less than* ``WATCH_TIMEOUT_SECONDS`` (300) and frees a wedged slot ~20×
# faster than the crash-only watchdog's ``STALENESS_DEADLINE_SECONDS`` (600) would bounce the pod,
# while staying generous enough to absorb a slow-but-live, loaded API server.
IMPERATIVE_REQUEST_TIMEOUT_SECONDS = 30.0

# The aggregated metrics API the capacity view's usage reads go through (slice 086). The
# ``kubernetes`` package ships no generated client for it, so both reads name the group, the version
# and the plural explicitly against the generic ``CustomObjectsApi``.
METRICS_GROUP = "metrics.k8s.io"
METRICS_VERSION = "v1beta1"

# The create outcome each already-exists classification ends in (slice 082) — ONE per liveness, so
# the line reports what actually happened: a pod that read ``absent`` raced away by itself, and
# saying the controller "waited, then created" would credit it with a wait that never ran. ``alive``
# is the success no-op and never reaches this map.
_CREATE_OUTCOMES = {
    PodLiveness.failed: "already-exists-dead → deleted + created",
    PodLiveness.terminating: "already-exists-terminating → waited, then created",
    PodLiveness.absent: "already-exists-absent → the name was already free; created",
}


class PodNameStillTaken(Exception):
    """The env pod's name was **still held** when :meth:`K8sClient.wait_for_pod_gone` hit
    ``POD_DELETE_WAIT_SECONDS``, so :meth:`K8sClient.create_pod` never created the new pod
    (slice 082).

    Its ``str()`` is the **account of the incident**, not a developer note: ``_bring_up`` logs it
    (the entry it records is title-only — no exception text on the wire, #268), so it is what
    whoever diagnoses this failure reads, and it says what the controller actually *did*. The
    original AlreadyExists 409 — whose message says the pod "already exists" — is kept as the
    **chained cause** (diagnostic context in the traceback) and never as the message: on the replace
    path the controller had itself just deleted that pod, so "already exists" would be a plain lie
    about the incident being read."""


def _name_still_taken(name: str, liveness: PodLiveness, *, deleted: bool) -> str:
    """The sentence :class:`PodNameStillTaken` carries. **Two incidents, two sentences** — they are
    not the same event and one message may not serve both:

    - the controller found a **corpse**, deleted it, and the pod was still there at the cap: the
      controller destroyed a pod and the replacement never went up;
    - the controller **deleted nothing** — the pod read ``terminating`` (it is going away under
      someone else's hand) or ``absent`` — and the name was still taken at the cap: the controller
      only waited.

    Both end the same way (no new pod, bring-up fails), but "who deleted the pod" is exactly the
    question slice 082's logs and error text exist to answer, so the message names it."""
    if deleted:
        return (
            f"pod {name} was dead ({liveness}) and the controller deleted it, but it was still "
            f"present {POD_DELETE_WAIT_SECONDS:.0f}s after the delete; the replacement pod was "
            f"never created"
        )
    return (
        f"pod {name} still holds the pod name — the controller did not delete it (it read as "
        f"{liveness}) — and it was still present {POD_DELETE_WAIT_SECONDS:.0f}s later; the new pod "
        f"was never created"
    )


def _log_mutation(kind: str, name: str, outcome: str) -> None:
    """The ONE line every mutating Kubernetes operation leaves: the object **kind**, its **name**
    and the **outcome**, at INFO (slice 082).

    This seam is the only place in the controller that touches the ``kubernetes`` client, so nothing
    can mutate the cluster unlogged — which is what lets the log answer *"did the controller delete
    that pod?"* on prd. The outcome vocabulary is settled and shared with ``create_pod``'s
    docstring (and with ``_name_still_taken``'s two sentences): ``created`` | ``replaced`` |
    ``already-exists-live → no-op`` | ``already-exists-terminating → waited, then created`` |
    ``already-exists-absent → the name was already free; created`` |
    ``already-exists-dead → deleted + created`` | ``already-exists-dead-not-gone`` |
    ``already-exists-terminating-not-gone`` | ``deleted`` | ``force-deleted (zero grace)`` |
    ``not-found (already gone)``.

    The two *-not-gone* failures are louder than INFO and carry their own sentences
    (:func:`_log_name_still_taken`); so is the corpse delete ``create_pod`` is about to make. Secret
    material never reaches a log line: only the Secret's **name** is ever logged."""
    logger.info("k8s %s %s: %s", kind, name, outcome)


def _log_name_still_taken(name: str, liveness: PodLiveness | None, *, deleted: bool) -> None:
    """The log's half of :func:`_name_still_taken` — **two failures, two lines**, for the same
    reason the error text has two sentences: the operator reads the error card and the log side by
    side, and they may not disagree about the one question this slice exists to answer.

    - ``already-exists-dead-not-gone`` — **the controller deleted a pod** and put nothing back.
    - ``already-exists-terminating-not-gone`` — the controller **deleted nothing** and only waited.

    The *terminating* failure is reached on **two** paths, and only one of them read a pod: the
    plain-AlreadyExists branch classified the existing pod (``liveness`` is what it *found*), while
    the object-being-deleted branch takes no ``get_pod`` at all — it has only the 409's own body.
    ``liveness=None`` is that path, and its line attributes no read: this module's whole currency is
    that its lines say what actually happened. The *"the controller deleted nothing"* clause is the
    same on both — it is the half that answers the operator's question, and it may never drift from
    the error card.

    Both are ``error``: a bring-up that destroyed a pod and then failed is the incident this slice
    was written for. Neither ever logs ``created`` — the create did not happen."""
    if deleted:
        logger.error(
            "k8s pod %s: already-exists-dead-not-gone — the pod was dead (%s) and the controller "
            "deleted it, but it was still present %.0fs later; no pod was created",
            name,
            liveness,
            POD_DELETE_WAIT_SECONDS,
        )
        return
    if liveness is None:
        logger.error(
            "k8s pod %s: already-exists-terminating-not-gone — the create 409'd with the pod "
            "already being deleted and the controller deleted nothing, but the name was still "
            "taken %.0fs later; no pod was created",
            name,
            POD_DELETE_WAIT_SECONDS,
        )
        return
    logger.error(
        "k8s pod %s: already-exists-terminating-not-gone — the pod read %s and the controller "
        "deleted nothing, but the name was still taken %.0fs later; no pod was created",
        name,
        liveness,
        POD_DELETE_WAIT_SECONDS,
    )


def _metrics_failure(exc: Exception) -> str:
    """A ONE-LINE reason for :func:`_log_metrics_unavailable`.

    An ``ApiException`` stringifies to its status line, its response headers **and** the raw JSON
    body — several lines — so the HTTP status is taken from the exception directly: it is the part
    that separates *the RBAC grant is not deployed* (403) from *no APIService registered* (404) and
    *the APIService is flapping* (503). Anything else — a read timeout, a connection error, a
    malformed payload — carries its type and message."""
    status = getattr(exc, "status", None)
    if status is not None:
        return f"HTTP {status}"
    return f"{type(exc).__name__}: {exc}"


def _log_metrics_unavailable(what: str, exc: Exception) -> None:
    """The ONE line an unanswered ``metrics.k8s.io`` read leaves: WARNING, no traceback (slice 086).

    An unavailable metrics API is an ordinary state of this dependency, not an incident — the RBAC
    grant is chart-deployed separately from the controller and this cluster's
    ``v1beta1.metrics.k8s.io`` flaps under the k8s-dqlite watch-cache freeze — so the line is a
    degradation notice an operator can grep for, never an ERROR and never a ``logger.exception``
    traceback for a failure the seam has already absorbed."""
    logger.warning(
        "metrics.k8s.io %s unavailable (%s); memory usage omitted", what, _metrics_failure(exc)
    )


def verify_api_certificate(environ: Mapping[str, str]) -> bool:
    """Whether to verify the Kubernetes API server's certificate. On unless the deployment
    explicitly opts out with a false-y :data:`K8S_VERIFY_SSL_ENV`: a value that is unset, blank or
    unrecognised verifies, so only a deliberate opt-out can weaken the connection.

    A cluster whose API-server CA certificate this build's X.509 verification rejects is what the
    opt-out is for — microk8s' carries no keyUsage extension, which Python 3.14 rejects ("CA cert
    does not include key usage extension")."""
    return (environ.get(K8S_VERIFY_SSL_ENV) or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _is_being_deleted_conflict(exc: Any) -> bool:
    """True only for the 409 raised when a same-named object is still Terminating — k8s
    reports it with a body/reason containing "object is being deleted". A plain
    AlreadyExists 409 (the object genuinely exists and is not being deleted) is *not* this."""
    if getattr(exc, "status", None) != 409:
        return False
    text = f"{getattr(exc, 'body', '') or ''} {getattr(exc, 'reason', '') or ''}".lower()
    return "being deleted" in text


def _is_already_exists_conflict(exc: Any) -> bool:
    """True for a plain AlreadyExists 409 — the object genuinely exists and is *not* being
    deleted. Disambiguated from the terminating-pod 409 (which carries its own wait-retry) so
    the two 409 shapes never cross wires: a "being deleted" 409 is explicitly excluded here."""
    if getattr(exc, "status", None) != 409:
        return False
    text = f"{getattr(exc, 'body', '') or ''} {getattr(exc, 'reason', '') or ''}".lower()
    return "already exists" in text and "being deleted" not in text


def _set_service_ports(service: Any, ports: list[dict[str, Any]]) -> None:
    """Set ``spec.ports`` on a live Service object in place, tolerating both the model-object
    shape (prod ``V1Service``) and a plain dict (the fake). Only ``spec.ports`` is touched, so
    the allocated ``clusterIP``/``clusterIPs`` and the LoadBalancer ingress on the object are
    preserved (slice 023, D8)."""
    spec = service["spec"] if isinstance(service, dict) else service.spec
    if isinstance(spec, dict):
        spec["ports"] = ports
    else:
        spec.ports = ports


def _merge_service_annotations(service: Any, annotations: dict[str, str]) -> None:
    """Merge ``annotations`` into ``metadata.annotations`` on a live Service object in place (dict
    or model object), so a reconcile pushes the composed exposure keys without touching the
    allocated ``clusterIP`` (slice 026) and without dropping an annotation another writer owns —
    on prd every env LoadBalancer Service carries MetalLB's ``metallb.io/ip-allocated-from-pool``
    beside the controller's own keys. A key the deployment stops configuring therefore stays on
    Services that already carry it."""
    meta = service["metadata"] if isinstance(service, dict) else service.metadata
    if isinstance(meta, dict):
        meta["annotations"] = {**(meta.get("annotations") or {}), **annotations}
    else:
        meta.annotations = {**(meta.annotations or {}), **annotations}


def _service_name(service: Any) -> str:
    """The object name of a live Service (dict in the fake, model object in prod)."""
    meta = service["metadata"] if isinstance(service, dict) else service.metadata
    return meta["name"] if isinstance(meta, dict) else meta.name


class K8sClient:
    def __init__(
        self,
        namespace: str,
        core_v1: Any,
        metrics_v1: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.namespace = namespace
        self.core_v1 = core_v1
        self.metrics_v1 = metrics_v1
        # Test seam: the create_pod retry loop's wait cap + inter-poll sleep run off these, so
        # tests are instant + deterministic. Defaulted to production values (slice 006 LV-01).
        self._clock = clock
        self._sleep = sleep

    @classmethod
    def connect(cls, namespace: str) -> K8sClient:
        """Load in-cluster config (falling back to a local kubeconfig) and build the two
        generated API objects. Imported lazily so the module is importable without a cluster."""
        import urllib3
        from kubernetes import client, config

        try:
            config.load_incluster_config()
            logger.info("loaded in-cluster kube config")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("loaded local kube config")

        cfg = client.Configuration.get_default_copy()
        # The CA bundle behind the verification is already wired by load_incluster_config()
        # (the ServiceAccount's ca.crt) — nothing here loads one. Opting out leaves the
        # connection authenticated by the ServiceAccount bearer token over the pod network.
        if not verify_api_certificate(os.environ):
            cfg.verify_ssl = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            logger.warning("k8s server-cert verification disabled (in-cluster, token-authed)")
        # CoreV1 (pods/services/secrets/configmaps) and CustomObjects (the aggregated
        # metrics.k8s.io reads, which have no generated client of their own) share one ApiClient.
        api_client = client.ApiClient(cfg)
        return cls(
            namespace,
            client.CoreV1Api(api_client),
            client.CustomObjectsApi(api_client),
        )

    def _timeout(self) -> dict[str, Any]:
        """The single timeout seam (#85): the per-call deadline kwargs spread into EVERY
        imperative read and write below, so no imperative path is ever issued untimed and there
        is no dual timed/untimed path. ``_request_timeout`` is the generic kwarg every generated
        ``kubernetes`` client method accepts (the watch already relies on this)."""
        return {"_request_timeout": IMPERATIVE_REQUEST_TIMEOUT_SECONDS}

    # --- reads -------------------------------------------------------------------------

    def list_pods(self) -> list[Any]:
        return self.core_v1.list_namespaced_pod(
            self.namespace, label_selector=MANAGED_SELECTOR, **self._timeout()
        ).items

    def list_services(self) -> list[Any]:
        return self.core_v1.list_namespaced_service(
            self.namespace, label_selector=MANAGED_SELECTOR, **self._timeout()
        ).items

    def list_front_services(self, env_id: str) -> list[Any]:
        """The env's per-port HTTPS-offload front Services (slice 026): selected by the env-id
        label AND the front-service marker presence, so this can never enumerate the main Service
        (no marker) nor a peer env. Used by the set-reconcile (to find stragglers) + teardown."""
        return self.core_v1.list_namespaced_service(
            self.namespace, label_selector=front_service_selector(env_id), **self._timeout()
        ).items

    def read_node(self, name: str) -> Any:
        return self.core_v1.read_node(name, **self._timeout())

    def list_nodes(self) -> list[Any]:
        return self.core_v1.list_node(**self._timeout()).items

    def get_pod(self, name: str) -> Any | None:
        return self._get(self.core_v1.read_namespaced_pod, name)

    def get_service(self, name: str) -> Any | None:
        return self._get(self.core_v1.read_namespaced_service, name)

    def get_secret(self, name: str) -> Any | None:
        return self._get(self.core_v1.read_namespaced_secret, name)

    def get_config_map(self, name: str) -> Any | None:
        return self._get(self.core_v1.read_namespaced_config_map, name)

    def ping(self) -> None:
        """Cheap reachability check for ``/readyz`` — lists pods with a small limit."""
        self.core_v1.list_namespaced_pod(self.namespace, limit=1, **self._timeout())

    # --- metrics.k8s.io reads: the only TOLERANT reads here ------------------------------
    #
    # Every other read on this class raises: a failure is an outage the caller has to see. These
    # two invert that — EVERY failure yields ``None`` (*absent*), because what they read is an
    # aggregated APIService, not the API server: its RBAC grant is chart-deployed separately from
    # the controller (so a 403 is the expected state until it lands), it may not be registered at
    # all (404), and on this cluster ``v1beta1.metrics.k8s.io`` flaps under the k8s-dqlite
    # watch-cache freeze (503). They serve an interactive operator request that must still answer
    # when usage figures are missing, which is also why neither retries: one attempt inside the
    # single 30s deadline, since a flapping APIService may not add seconds of latency to a request
    # the next one re-reads anyway. ``None`` is *no reading* and never zero — the two are different
    # answers and stay distinct here.

    def read_node_memory_usage(self, name: str) -> int | None:
        """The named node's memory usage in bytes from ``NodeMetrics`` (cluster-scoped), or ``None``
        when the metrics API did not answer — a node it reports no sample for included."""
        try:
            obj = self.metrics_v1.get_cluster_custom_object(
                METRICS_GROUP, METRICS_VERSION, "nodes", name, **self._timeout()
            )
            return parse_quantity(obj["usage"]["memory"])
        except Exception as exc:  # noqa: BLE001 — tolerant by design: see the section comment above
            _log_metrics_unavailable("NodeMetrics", exc)
            return None

    def list_pod_memory_usage(self) -> dict[str, int] | None:
        """The namespace's per-pod memory usage in bytes, keyed by pod name, or ``None`` when the
        metrics API did not answer.

        A ``PodMetrics`` object carries no pod-level total, so a pod's usage is the **sum over its
        containers**. A pod the metrics API holds no sample for is simply absent from the mapping —
        which is why a whole unavailable read is ``None`` rather than an empty dict: "no pod has a
        sample yet" and "there is no metrics API" are different answers."""
        try:
            payload = self.metrics_v1.list_namespaced_custom_object(
                METRICS_GROUP, METRICS_VERSION, self.namespace, "pods", **self._timeout()
            )
            return {
                item["metadata"]["name"]: sum(
                    parse_quantity(container["usage"]["memory"]) for container in item["containers"]
                )
                for item in payload["items"]
            }
        except Exception as exc:  # noqa: BLE001 — tolerant by design: see the section comment above
            _log_metrics_unavailable("PodMetrics", exc)
            return None

    # --- writes (imperative per-env CRUD, no exec) -------------------------------------

    def apply_config_map(self, body: dict[str, Any]) -> None:
        self._create_or_replace(
            "configmap",
            self.core_v1.create_namespaced_config_map,
            self.core_v1.replace_namespaced_config_map,
            body,
        )

    def apply_secret(self, body: dict[str, Any]) -> None:
        # The kind + the object NAME reach the log; the Secret's data never does (code-style.md).
        self._create_or_replace(
            "secret",
            self.core_v1.create_namespaced_secret,
            self.core_v1.replace_namespaced_secret,
            body,
        )

    def create_service(self, body: dict[str, Any]) -> None:
        """Reconcile the env Service in place (slice 023, D8). If it is absent, create it. If it
        is present, read-modify-write its ``spec.ports`` to the freshly-composed set and merge in
        the composed exposure annotations, while **preserving the allocated
        ``clusterIP``/``clusterIPs`` and the LoadBalancer ingress identity** (its LB IP is held
        for the env's lifetime — R13): those live on the read object and are never copied from the
        composed body, which carries none. Re-stamping the annotations is what lets a changed DNS
        suffix or annotation template reach a running env (slice 201). No delete-and-recreate.
        This serves both an operator Retry re-driving the bring-up (no 409 on the existing
        Service) and a ``start``/restart applying ``ports:``/``expose:`` deltas to the LB (#68)."""
        name = body["metadata"]["name"]
        existing = self.get_service(name)
        if existing is None:
            self.core_v1.create_namespaced_service(self.namespace, body=body, **self._timeout())
            _log_mutation("service", name, "created")
            return
        _set_service_ports(existing, body["spec"]["ports"])
        _merge_service_annotations(existing, body["metadata"]["annotations"])
        self.core_v1.replace_namespaced_service(
            name, self.namespace, body=existing, **self._timeout()
        )
        _log_mutation(
            "service",
            name,
            "replaced (annotations + ports updated, clusterIP + LB IP preserved)",
        )

    def reconcile_front_services(self, env_id: str, desired: list[dict[str, Any]]) -> None:
        """Converge the env's HTTPS-offload front Services to ``desired`` (slice 026, D086),
        keyed by object name. For each desired Service: create when absent, else read-modify-write
        its ``spec.ports`` in place and merge in its composed annotations — preserving the
        allocated ``clusterIP`` (mirror the slice-023 D8 in-place idiom). Delete every existing
        front Service (enumerated by the env-id + marker selector) whose name is not in ``desired``
        (404-tolerant). ``desired=[]`` correctly deletes ALL of the env's front Services (offload
        turned fully off)."""
        existing = {_service_name(svc): svc for svc in self.list_front_services(env_id)}
        desired_by_name = {body["metadata"]["name"]: body for body in desired}

        # One line per OBJECT, not one aggregate summary per reconcile: the straggler deletes
        # already log through ``delete_service``, so a summary on top would say the same thing twice
        # and would still not name the objects an incident is about (slice 082).
        for name, body in desired_by_name.items():
            current = existing.get(name)
            if current is None:
                self.core_v1.create_namespaced_service(self.namespace, body=body, **self._timeout())
                _log_mutation("service", name, "created")
            else:
                _merge_service_annotations(current, body["metadata"]["annotations"])
                _set_service_ports(current, body["spec"]["ports"])
                self.core_v1.replace_namespaced_service(
                    name, self.namespace, body=current, **self._timeout()
                )
                _log_mutation("service", name, "replaced (annotations + ports updated)")

        for name in [name for name in existing if name not in desired_by_name]:
            self.delete_service(name)

    def create_pod(self, body: dict[str, Any]) -> None:
        """Create the env pod, idempotently. The happy path (first-time create, or a /start when
        the old pod is already gone) creates and returns with no extra reads. Two 409 shapes are
        handled distinctly:

        - **"object is being deleted"** — the restart racing the old pod's termination
          grace period: poll until the same-named pod is gone and retry, capped at
          ``POD_DELETE_WAIT_SECONDS``. On timeout the original 409 re-raises (slice 006 LV-01,
          #67) and propagates up through _bring_up's except → status ``error``.
        - **plain AlreadyExists** — a same-named pod genuinely holds the name. **One** read
          (``get_pod``, classified by the single :func:`~kubecoder_controller.live.
          pod_liveness_from_obj` predicate — never a state guessed from the 409 body) splits it:

          - **alive** — an operator Retry re-driving a bring-up whose pod is already up: a success
            no-op that leaves the existing pod in place; not deleted, not replaced, the create not
            re-attempted (slice 023, D7).
          - **dead** — an evicted corpse: the pod object outlives a node-pressure eviction, and env
            pods are ``restartPolicy: Always``, so nothing will ever revive it. It holds the name,
            so leaving it in place made the operator's Retry a guaranteed no-op — only Kill + Start
            recovered the env. Delete it, then create the new pod (slice 082).

        Outcomes: ``created`` | ``already-exists-live`` → no-op | ``already-exists-terminating`` →
        waited, then created | ``already-exists-dead`` → deleted + created. Two failure outcomes,
        both raising :class:`PodNameStillTaken` (the name was still taken at
        ``POD_DELETE_WAIT_SECONDS``, so **the create never happened**), and they are **not** the
        same incident — the message says which one occurred, because "did the controller delete the
        pod?" is the question this seam's error text exists to answer:

        - ``already-exists-dead-not-gone`` — the corpse was **deleted** and it did not go.
        - ``already-exists-terminating-not-gone`` — the controller **deleted nothing** (the pod read
          ``terminating``/``absent``) and the name never freed. The *object-being-deleted* branch
          above logs this same outcome when its wait times out — it deleted nothing either — but it
          classified no pod, so its line claims no read (``_log_name_still_taken``); it raises the
          raw 409 rather than :class:`PodNameStillTaken`.

        The original 409 is chained (``raise … from exc``) as diagnostic context; it is never the
        message, because it says the pod "already exists" — which, on the replace path, the
        controller had just made false itself.

        **Why the ``[delete → recreate]`` window is safe.** It is the one interval in which the env
        carries the pod-alive marker with no pod — precisely what the departure detector's absent
        branch fires on (slice 082 INVARIANT, "The pod deletes"). This method is only ever called
        from inside ``_bring_up``'s ``with self._gate.job(...)`` slot, and the detector's
        epoch/in-flight gate suppresses it for as long as that slot is held. The
        ``…-not-gone`` raise above **does** exit the window between the delete and the create — and
        that exit is safe for a second reason, which has to hold: ``_bring_up``'s ``except
        Exception`` → ``_record_attempt_error`` sits **inside** the same ``with`` block
        (``environment_service.py``), and it satisfies one of ``departure._suspect``'s two terms
        either way. It records the failure while the slot is still held — tripping the detector's
        no-recorded-error gate — *unless* a stop/kill/delete superseded the attempt, in which case
        that same supersede's ``set_op`` has already moved the op out of ``BRINGUP_OPS`` and dropped
        the pod-alive marker, which is what makes recording nothing safe there. There is no instant
        at which the env sits marked, pod-less, error-free **and** slot-free. A future exit from
        this window must keep that true.

        Any other 409 or status re-raises unchanged."""
        from kubernetes.client.rest import ApiException

        name = body["metadata"]["name"]
        try:
            self.core_v1.create_namespaced_pod(self.namespace, body=body, **self._timeout())
            _log_mutation("pod", name, "created")
            return
        except ApiException as exc:
            if _is_already_exists_conflict(exc):
                # READ #3 (slice 082): the read that decides whether a pod is DESTROYED, so all four
                # of its outcomes are logged — never just the two that end in a mutation. The line
                # sits at this call site (not inside ``get_pod`` or ``pod_liveness_from_obj``, which
                # cannot see why the read was taken and would fire for every caller alike).
                liveness = pod_liveness_from_obj(self.get_pod(name))
                if liveness is PodLiveness.alive:
                    _log_mutation(
                        "pod", name, "already-exists-live → no-op (the pod is left in place)"
                    )
                    return
                deleted = liveness is PodLiveness.failed
                if deleted:
                    logger.warning(
                        "k8s pod %s: the existing pod read %s — a corpse holding the name; "
                        "deleting it and creating a new one",
                        name,
                        liveness,
                    )
                    self.delete_pod(name)
                elif liveness is PodLiveness.terminating:
                    logger.info(
                        "k8s pod %s: the existing pod read %s — the name is on its way out; "
                        "waiting for it to free up",
                        name,
                        liveness,
                    )
                else:
                    # ``absent``: the 409'd pod raced away between the create and the read, so the
                    # name is already free. Nothing is waited for and nothing is deleted — and the
                    # outcome below says so rather than borrowing the terminating one's sentence.
                    logger.info(
                        "k8s pod %s: the existing pod read %s — the pod raced away; the name is "
                        "already free",
                        name,
                        liveness,
                    )
                # The corpse just deleted, a pod that started terminating between the create and
                # the read, or one that raced away entirely: the name is on its way out. Wait for
                # it (an already-gone pod returns at once), then create.
                if not self.wait_for_pod_gone(name):
                    # The two failure outcomes, told apart HERE — the caller holds ``deleted``, the
                    # wait does not (see :meth:`wait_for_pod_gone`).
                    _log_name_still_taken(name, liveness, deleted=deleted)
                    message = _name_still_taken(name, liveness, deleted=deleted)
                    raise PodNameStillTaken(message) from exc
                outcome = _CREATE_OUTCOMES[liveness]
            elif _is_being_deleted_conflict(exc):
                if not self.wait_for_pod_gone(name):
                    # A pod the controller never touched, still Terminating at the cap: the same
                    # failure outcome as the read-it-terminating branch above (it deleted nothing).
                    # No classify is taken on this path — only the 409's body spoke — so the line
                    # attributes no read (``liveness=None``); the outcome name is unchanged.
                    # The raw 409 re-raises unchanged — its own text is honest (slice 006 LV-01).
                    _log_name_still_taken(name, None, deleted=False)
                    raise exc  # still terminating at the cap → propagate → _bring_up → error
                outcome = _CREATE_OUTCOMES[PodLiveness.terminating]
            else:
                raise
        self.core_v1.create_namespaced_pod(self.namespace, body=body, **self._timeout())
        _log_mutation("pod", name, outcome)

    def wait_for_pod_gone(self, name: str) -> bool:
        """Poll ``get_pod`` until the same-named (Terminating) pod is gone, capped at
        ``POD_DELETE_WAIT_SECONDS``. Returns ``True`` once it is gone within the cap, ``False`` if
        the cap is hit while it is still present. Used both by :meth:`create_pod` (recreate-after-
        terminate) and by teardown (wait-before-remove-folder — R-003).

        READ #4 (slice 082): a wait that actually had to **poll** is itself the diagnostic signal —
        *how long did the pod take to go* — so it logs its outcome (gone, or the cap hit). A wait
        whose pod was already gone polls nothing and stays silent.

        Both log lines are **neutral about who deleted the pod**: this method cannot know. Only the
        caller holds that (``create_pod``'s ``deleted`` flag), and it is the caller that names the
        failure outcome — the same split :func:`_name_still_taken` makes in the error text."""
        start = self._clock()
        polls = 0
        while self.get_pod(name) is not None:
            if self._clock() - start >= POD_DELETE_WAIT_SECONDS:
                logger.warning(
                    "k8s pod %s: still present %.0fs into the wait; giving up on the wait",
                    name,
                    POD_DELETE_WAIT_SECONDS,
                )
                return False
            polls += 1
            self._sleep(POD_DELETE_POLL_SECONDS)
        if polls:
            logger.info(
                "k8s pod %s: waited %.1fs for the pod to go — it is gone (%d poll(s))",
                name,
                self._clock() - start,
                polls,
            )
        return True

    def wait_for_service_address(self, name: str, *, cancelled: Callable[[], bool]) -> str | None:
        """The IPv4 address the load balancer gave the Service, polled for until it is there, capped
        at ``SERVICE_ADDRESS_WAIT_SECONDS``. ``None`` at the cap, and as soon as ``cancelled`` says
        that nobody waits for it any more. A Service that holds one already answers on the first
        read; a wait that had to poll logs how it ended."""
        start = self._clock()
        polls = 0
        while True:
            address = live_service_from_obj(self.get_service(name)).ipv4
            if address is not None:
                if polls:
                    logger.info(
                        "k8s service %s: waited %.1fs for the load balancer's address (%d poll(s))",
                        name,
                        self._clock() - start,
                        polls,
                    )
                return address
            if cancelled():
                return None
            if self._clock() - start >= SERVICE_ADDRESS_WAIT_SECONDS:
                logger.warning(
                    "k8s service %s: the load balancer gave no IPv4 address within %.0fs; giving "
                    "up on the wait",
                    name,
                    SERVICE_ADDRESS_WAIT_SECONDS,
                )
                return None
            polls += 1
            self._sleep(SERVICE_ADDRESS_POLL_SECONDS)

    def delete_front_services(self, env_id: str) -> None:
        """Delete all of the env's HTTPS-offload front Services by marker (slice 026, CT-06):
        they carry generated names, so enumerate them by the env-id + marker selector and delete
        each (404-tolerant). Used by teardown."""
        for svc in self.list_front_services(env_id):
            self.delete_service(_service_name(svc))

    def delete_pod(self, name: str) -> None:
        self._delete("pod", self.core_v1.delete_namespaced_pod, name)

    def force_delete_pod(self, name: str) -> None:
        """Force-delete the pod: an immediate, zero-grace deletion (slice 051, CT-01) for the Kill
        escape hatch — a pod ignoring graceful termination is removed at once. Routes through the
        same 404-tolerant, timed delete seam as ``delete_pod`` (graceful deletion is unchanged for
        stop/teardown); the only difference is the zero ``grace_period_seconds``.

        That difference reaches the **log**: a Kill destroys the pod where it stands (a truncated
        ``state/`` write is a normal consequence) and a Stop lets it shut down, so the one line the
        seam leaves must not read the same for both."""
        self._delete(
            "pod",
            self.core_v1.delete_namespaced_pod,
            name,
            outcome="force-deleted (zero grace)",
            grace_period_seconds=0,
        )

    def delete_service(self, name: str) -> None:
        self._delete("service", self.core_v1.delete_namespaced_service, name)

    def delete_secret(self, name: str) -> None:
        self._delete("secret", self.core_v1.delete_namespaced_secret, name)

    def delete_config_map(self, name: str) -> None:
        self._delete("configmap", self.core_v1.delete_namespaced_config_map, name)

    # --- helpers ----------------------------------------------------------------------

    def _get(self, read_fn: Any, name: str) -> Any | None:
        # A ROUTINE read: it says nothing about what the controller did, so its happy path is silent
        # (slice 082). The reads that *decide* something log at their call site, where the branch
        # they decide is in hand — never here, which cannot tell one caller from another.
        from kubernetes.client.rest import ApiException

        try:
            return read_fn(name, self.namespace, **self._timeout())
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def _create_or_replace(
        self, kind: str, create_fn: Any, replace_fn: Any, body: dict[str, Any]
    ) -> None:
        # ``kind`` is carried in because the outcome line names it and this helper cannot derive it
        # from the two API functions it was handed (slice 082).
        from kubernetes.client.rest import ApiException

        name = body["metadata"]["name"]
        try:
            create_fn(self.namespace, body=body, **self._timeout())
        except ApiException as exc:
            if exc.status == 409:  # already exists → replace in place
                replace_fn(name, self.namespace, body=body, **self._timeout())
                _log_mutation(kind, name, "replaced")
            else:
                raise
        else:
            _log_mutation(kind, name, "created")

    def _delete(
        self, kind: str, delete_fn: Any, name: str, *, outcome: str = "deleted", **opts: Any
    ) -> None:
        # ``outcome`` is the line the successful delete leaves: "deleted" for every graceful one,
        # overridden by ``force_delete_pod`` so a Kill is not indistinguishable from a Stop.
        from kubernetes.client.rest import ApiException

        try:
            delete_fn(name, self.namespace, **opts, **self._timeout())
        except ApiException as exc:
            if exc.status != 404:  # already gone is success
                raise
            # A 404 is success, and the line says so — "deleted" would be a lie about an object this
            # controller never removed.
            _log_mutation(kind, name, "not-found (already gone)")
        else:
            _log_mutation(kind, name, outcome)
