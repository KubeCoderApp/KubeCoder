"""K8sClient.create_pod retry behaviour (slice 006 LV-01, #67; slice 082).

The restart deletes the pod then immediately recreates it; the old pod is still
Terminating, so the create raises a 409 whose body says the object "is being deleted". These
tests drive that seam directly: the happy path takes no extra read, the "being deleted" 409
polls until the pod clears then recreates, a plain 409 / other status re-raises, and a
genuinely stuck delete re-raises the original 409 after the 60s cap (with the clock + sleep
seams making it instant + deterministic).

The plain-AlreadyExists 409 splits (slice 082): **one** read classifies the same-named pod through
the single ``live.pod_liveness_from_obj`` predicate — a **live** pod is left in place (the D7 no-op)
and a **dead** one (an evicted corpse holding the name) is deleted and replaced, so the operator's
Retry actually recovers the env. Both the raw-dict shape the fake serves and the model-object shape
production serves are exercised, because a dict-only classification would pass every test here and
misbehave against a ``V1Pod``.

When that same-named pod is still there at the cap the create never happens and ``create_pod``
raises ``PodNameStillTaken``, whose ``str()`` is the account of the incident — read in the
controller's log since slice 111 curated the bring-up catch-all down to a title-only entry, not on
the operator's card. The tests below still pin what it *says*: the controller's own delete is named
where it happened, never claimed where it did not, and the word "already exists" (the chained 409's,
about a pod the controller had just deleted) never appears in it.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any

import pytest

from kubecoder_contracts import EnvIssue, EnvStatus, IssueSeverity
from kubecoder_controller import k8s as k8s_module
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import front_service_labels
from kubecoder_controller.environment_service import _BRING_UP_FAILED_DETAIL
from kubecoder_controller.k8s import (
    IMPERATIVE_REQUEST_TIMEOUT_SECONDS,
    K8S_VERIFY_SSL_ENV,
    POD_DELETE_WAIT_SECONDS,
    SERVICE_ADDRESS_POLL_SECONDS,
    SERVICE_ADDRESS_WAIT_SECONDS,
    K8sClient,
    PodNameStillTaken,
    verify_api_certificate,
)
from kubecoder_controller.live import PodLiveness
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.watch import WATCH_TIMEOUT_SECONDS

from .conftest import FakeCoreV1, FakeMetricsV1, VirtualClock, make_context, now, write_env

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
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            return body

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            reads.append(name)
            raise AssertionError("happy path must not poll")

    K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)
    assert reads == []  # first-attempt success → zero get_pod calls


def test_create_pod_retries_when_old_pod_is_terminating() -> None:
    state: dict[str, Any] = {"creates": 0, "reads": 0, "recreate_body": None}
    pods: dict[str, Any] = {}

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            state["creates"] += 1
            if state["creates"] == 1:  # old pod still Terminating
                raise _api_exception(
                    409, body='object is being deleted: pods "env-pod" already exists'
                )
            state["recreate_body"] = body  # capture the body the successful recreate received
            pods[body["metadata"]["name"]] = body  # the fake now holds the recreated pod
            return body

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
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


def test_create_pod_plain_already_exists_leaves_a_live_pod_in_place() -> None:
    # CT-28 (TS-04-01; slice 023 D7, refined by slice 082): a plain AlreadyExists 409 whose pod is
    # ALIVE is still a success no-op — not deleted, not replaced, one create attempt, no exception.
    # What changed is the *reason*, not the behaviour: the branch now takes exactly ONE read to
    # decide alive-vs-dead (it may no longer assume "exists" means "healthy"), and that read is all
    # it may take — no polling.
    state = {"creates": 0, "reads": 0, "deletes": 0}

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            state["creates"] += 1
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            state["reads"] += 1
            return {"metadata": {"name": name}, "status": {"phase": "Running"}}

        def delete_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            state["deletes"] += 1

    K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)  # does not raise
    assert state["creates"] == 1  # one attempt; the no-op never re-creates
    assert state["reads"] == 1  # exactly one liveness read — the decision, not a poll loop
    assert state["deletes"] == 0  # a live pod is never deleted out from under a Retry


def test_create_pod_reraises_non_409() -> None:
    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            raise _api_exception(500, body="boom")

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            raise AssertionError("a non-409 must not poll")

    with pytest.raises(Exception) as exc:
        K8sClient("ns", Core(), None, sleep=lambda _s: None).create_pod(POD)
    assert exc.value.status == 500


def test_create_pod_reraises_original_409_on_timeout() -> None:
    # A genuinely stuck delete: the pod never clears. The clock seam jumps past the 60s cap so
    # the retry gives up and re-raises the original "being deleted" 409 (→ _bring_up → error).
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            raise _api_exception(409, body='object is being deleted: pods "env-pod" already exists')

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return POD  # always present (stuck Terminating)

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)
    with pytest.raises(Exception) as exc:
        client.create_pod(POD)
    assert exc.value.status == 409
    assert "being deleted" in (exc.value.body or "")


# --- wait_for_pod_gone (slice 062, TS-06): the public pod-gone wait teardown reuses ----


def test_wait_for_pod_gone_returns_true_when_pod_clears() -> None:
    # TS-06-01: a present pod that clears within the cap (linger polls tick it down) → True once
    # get_pod returns None. linger=2 → present for one poll, then gone on the next.
    core = FakeCoreV1(linger_delete_polls=2)
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    core.delete_namespaced_pod("env-pod", "ns")  # marks it Terminating for two read polls
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    assert client.wait_for_pod_gone("env-pod") is True


def test_wait_for_pod_gone_returns_false_on_timeout() -> None:
    # TS-06-02: a pod that never clears (always present) → False at the cap, with the clock seam
    # advancing past POD_DELETE_WAIT_SECONDS and the sleep seam a no-op (instant + deterministic).
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return {"metadata": {"name": name}}  # always present (stuck Terminating)

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)
    assert client.wait_for_pod_gone("env-pod") is False


# --- wait_for_service_address: the address a new Service gets in the load balancer's time --


class AnsweringCore:
    """Answers each read of a Service with the next of ``ingresses``, and then with the last one,
    in the model-object shape the real client hands back."""

    def __init__(self, *ingresses: list[str]) -> None:
        self._ingresses = list(ingresses)
        self.reads = 0

    def read_namespaced_service(self, _name: str, _ns: str, **_kw: Any) -> Any:
        self.reads += 1
        ips = self._ingresses.pop(0) if len(self._ingresses) > 1 else self._ingresses[0]
        ingress = [SimpleNamespace(ip=ip) for ip in ips] or None
        return SimpleNamespace(
            status=SimpleNamespace(load_balancer=SimpleNamespace(ingress=ingress))
        )


def test_wait_for_service_address_polls_until_there_is_an_ipv4_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An IPv6 address is none, so the wait goes on until the other one is beside it. How long it
    # took is worth a line; an address that was there from the start is not.
    clock = VirtualClock()
    core = AnsweringCore([], ["2001:db8::37"], ["2001:db8::37", "192.0.2.37"])
    client = K8sClient("ns", core, None, clock=clock.now, sleep=clock.sleep)

    with caplog.at_level(logging.INFO, logger=k8s_module.logger.name):
        assert client.wait_for_service_address("env", cancelled=lambda: False) == "192.0.2.37"
    assert core.reads == 3
    assert clock.now() == 2 * SERVICE_ADDRESS_POLL_SECONDS
    assert len(caplog.records) == 1
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=k8s_module.logger.name):
        assert client.wait_for_service_address("env", cancelled=lambda: False) == "192.0.2.37"
    assert core.reads == 4
    assert caplog.records == []


def test_wait_for_service_address_gives_up_at_its_cap(caplog: pytest.LogCaptureFixture) -> None:
    clock = VirtualClock()
    client = K8sClient("ns", AnsweringCore([]), None, clock=clock.now, sleep=clock.sleep)

    with caplog.at_level(logging.WARNING, logger=k8s_module.logger.name):
        assert client.wait_for_service_address("env", cancelled=lambda: False) is None
    assert clock.now() == SERVICE_ADDRESS_WAIT_SECONDS
    assert len(caplog.records) == 1


def test_wait_for_service_address_ends_as_soon_as_it_is_cancelled() -> None:
    clock = VirtualClock()
    core = AnsweringCore([])
    client = K8sClient("ns", core, None, clock=clock.now, sleep=clock.sleep)

    assert client.wait_for_service_address("env", cancelled=lambda: core.reads == 2) is None
    assert clock.now() == SERVICE_ADDRESS_POLL_SECONDS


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


# --- create_pod replaces a DEAD same-named pod (slice 082, CT-27/CT-28/CT-29) ----------
#
# A node-pressure eviction leaves the pod object behind (phase Failed / reason Evicted). Env pods
# are restartPolicy: Always and nothing recreates them, so that corpse is terminally dead — and it
# holds the pod NAME, which is what made the operator's Retry a guaranteed no-op before this slice
# (only Kill + Start recovered the env). A re-driven bring-up must replace it.

CORPSE = {
    "metadata": {"name": "env-pod"},
    "status": {"phase": "Failed", "reason": "Evicted"},
    "marker": "corpse",
}


def test_create_pod_replaces_a_dead_pod_via_fake() -> None:
    # CT-27: a same-named pod in a failed phase → the corpse is DELETED and the new pod CREATED
    # (two API operations, both landing in the fake: the delete is recorded and the new body is the
    # one the cluster now holds).
    core = FakeCoreV1()
    core.pods_named["env-pod"] = dict(CORPSE)
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    assert ("pod", "env-pod") in core.deleted  # the corpse was deleted...
    assert core.pods_named["env-pod"]["marker"] == "new"  # ...and the new pod took its name


class _ExistingPodCore:
    """A CoreV1 stand-in that holds ONE same-named pod: the create raises a plain AlreadyExists 409
    while it is present, the read serves it back, and the delete removes it (so a replace can then
    create). ``existing`` is served verbatim — a plain dict (what ``FakeCoreV1`` and the apiserver's
    JSON round-trip look like) **or** an attribute-style model object (what the real ``kubernetes``
    client returns: a ``V1Pod``) — which is what makes the dual-shape parametrisation below real."""

    def __init__(self, existing: Any) -> None:
        self.existing = existing
        self.creates: list[Any] = []
        self.deletes: list[str] = []
        self.reads = 0

    def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
        self.creates.append(body)
        if self.existing is not None:
            raise _api_exception(409, body='pods "env-pod" already exists')
        self.existing = body
        return body

    def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.reads += 1
        if self.existing is None:
            raise _api_exception(404)
        return self.existing

    def delete_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.deletes.append(name)
        self.existing = None


def _model_pod(phase: str) -> Any:
    """A pod as the real client hands it back: attributes, not keys (a ``V1Pod`` stand-in)."""
    return SimpleNamespace(
        metadata=SimpleNamespace(name="env-pod", deletion_timestamp=None),
        status=SimpleNamespace(phase=phase, reason="Evicted" if phase == "Failed" else None),
        spec=SimpleNamespace(node_name="srvk8s4"),
    )


@pytest.mark.parametrize(
    ("shape", "existing", "replaced"),
    [
        # The trap: a pod object with NO status at all (what the fake's write path stores, and what
        # a just-created pod looks like before the kubelet reports). It must default to NOT-dead —
        # the safe direction: leave it in place.
        ("dict-without-status", {"metadata": {"name": "env-pod"}}, False),
        ("dict-alive", {"metadata": {"name": "env-pod"}, "status": {"phase": "Running"}}, False),
        ("dict-failed", CORPSE, True),
        # The same two questions asked of a MODEL object: a dict-only walk would answer both wrong
        # in production (every `.get(...)` would miss), which no fake-served test could catch.
        ("model-alive", _model_pod("Running"), False),
        ("model-failed", _model_pod("Failed"), True),
    ],
)
def test_create_pod_classifies_both_object_shapes(
    shape: str, existing: Any, replaced: bool
) -> None:
    # CT-29: the alive/dead decision runs over the raw object through the ONE extraction
    # (live_pod_from_obj → pod_liveness), so it behaves identically on the dict the fake serves and
    # on the model object production serves.
    core = _ExistingPodCore(existing)
    new_body = {"metadata": {"name": "env-pod"}, "marker": "new"}

    K8sClient("ns", core, None, sleep=lambda _s: None).create_pod(new_body)

    if replaced:
        assert core.deletes == ["env-pod"]  # dead → deleted...
        assert core.creates[-1] is new_body  # ...and the new pod created in its place
        assert len(core.creates) == 2  # the 409'd attempt, then the real one
        # ONE read decides alive-vs-dead; the second is wait_for_pod_gone confirming the name is
        # free (the same wait the terminating-409 branch runs — no second wait was invented).
        assert core.reads == 2
    else:
        assert core.deletes == []  # alive (or unknowable) → left alone
        assert len(core.creates) == 1  # the create is never re-attempted
        assert core.existing is existing  # the existing pod is untouched
        assert core.reads == 1  # exactly one read: the decision, then nothing


def test_the_dead_or_alive_decision_delegates_to_the_one_predicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CT-10: create_pod does not classify the pod itself — it hands the raw object to the single
    # predicate (live.pod_liveness_from_obj), the same one the pod-alive marker's stamp and the
    # departure detector's confirming read ask. Forcing that predicate to `alive` against a pod the
    # seam can plainly see is Failed proves there is no second phase check hiding in k8s.py: a
    # private one would replace the corpse regardless of the verdict.
    seen: list[Any] = []

    def spy(obj: Any) -> PodLiveness:
        seen.append(obj)
        return PodLiveness.alive

    monkeypatch.setattr(k8s_module, "pod_liveness_from_obj", spy)
    core = _ExistingPodCore(CORPSE)

    K8sClient("ns", core, None, sleep=lambda _s: None).create_pod(POD)

    assert seen == [CORPSE]  # the raw object went to the predicate...
    assert core.deletes == []  # ...and the seam obeyed its verdict, not a phase of its own


# --- the corpse was deleted and it did not go (slice 082, CT-27b) -----------------------
#
# The one failure the replace path added. What propagates out of create_pod here is the incident's
# account — logged by `_bring_up`, which records a title-only error rather than putting an
# exception repr on the wire (slice 111) — and it has to be true: the controller deleted this pod,
# so it may not report that the pod "already exists".

TERMINATING_POD = {
    "metadata": {"name": "env-pod", "deletion_timestamp": "2026-07-14T10:00:00Z"},
    "status": {"phase": "Running"},
}


def test_create_pod_names_its_own_delete_when_the_corpse_will_not_go() -> None:
    # CT-27b: a corpse holding the name, whose delete never clears (the fake lingers it far past
    # the cap; the clock seam jumps past POD_DELETE_WAIT_SECONDS so the wait gives up at once and
    # the test stays instant). The bring-up still fails — but with an honest account of the
    # incident: the pod was dead, THE CONTROLLER DELETED IT, it was still there at the cap, and the
    # replacement was never created. The original 409 is chained context, not the message.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])
    core = FakeCoreV1(linger_delete_polls=99)  # the deleted pod lingers past every poll we take
    core.pods_named["env-pod"] = dict(CORPSE)
    client = K8sClient("ns", core, None, clock=lambda: next(clock), sleep=lambda _s: None)

    with pytest.raises(PodNameStillTaken) as caught:
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    detail = str(caught.value)
    assert ("pod", "env-pod") in core.deleted  # the controller destroyed the pod...
    assert "already exists" not in detail  # ...so the operator may NOT be told it still exists
    assert "the controller deleted it" in detail  # what actually happened, named
    assert f"{POD_DELETE_WAIT_SECONDS:.0f}s" in detail  # and how long it waited before giving up
    assert "never created" in detail  # the create did not happen
    assert core.pods_named["env-pod"]["marker"] == "corpse"  # ...as the fake confirms
    assert caught.value.__cause__.status == 409  # the 409 survives as diagnostic context


def test_create_pod_does_not_claim_a_delete_it_never_made() -> None:
    # CT-27b, the other half: the plain-AlreadyExists 409's pod reads TERMINATING — going away under
    # someone else's hand — so the seam deletes nothing and only waits, and the name is still taken
    # at the cap. The same failure type, a different incident: the message must not credit the
    # controller with a delete it never made. One message may not serve both cases.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return TERMINATING_POD  # on its way out, and it never actually goes

        def delete_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            raise AssertionError("a terminating pod is not the controller's to delete")

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)

    with pytest.raises(PodNameStillTaken) as caught:
        client.create_pod(POD)

    detail = str(caught.value)
    assert "the controller did not delete it" in detail  # no delete happened — do not claim one
    assert "terminating" in detail  # what the read actually saw
    assert "already exists" not in detail
    assert caught.value.__cause__.status == 409


# --- the operator's Retry, end to end (slice 082, CT-27) --------------------------------

RETRY_ENV = "pvginkel-da-abc123"
RETRY_REPO = "pvginkel/DesignAssistant"
RETRY_MANIFEST = {"cwd": "DesignAssistant"}  # port-less: no Service, so this stays a pod story


def test_a_start_against_an_evicted_corpse_recovers_the_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-27, end to end: an env in `error` whose evicted pod is still lying there. The operator's
    # Retry (/start, run inline by make_context's InlineExecutor) re-drives the bring-up, whose
    # create_pod now finds the corpse, deletes it and creates the replacement — so the env leaves
    # `error` under a Start ALONE. Before slice 082 this needed a Kill first, and Start alone was a
    # guaranteed no-op (the corpse held the pod name and was treated as "already exists → fine").
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, RETRY_ENV, RETRY_REPO, op=EnvOp.start, manifest=RETRY_MANIFEST)
    metadata_store.append_issue(
        RETRY_ENV, EnvIssue(severity=IssueSeverity.error, title="pod evicted", time=now())
    )
    name = naming.pod_name(RETRY_ENV)
    # The corpse, as the apiserver holds it: it owns the pod NAME (so the bring-up's create hits the
    # plain AlreadyExists 409) and reads back Failed.
    core.pods_named[name] = {
        "metadata": {"name": name},
        "status": {"phase": "Failed", "reason": "Evicted"},
        "marker": "corpse",
    }
    assert context.store.get(RETRY_ENV).status is EnvStatus.error

    context.env_service.start(RETRY_ENV)

    assert ("pod", name) in core.deleted  # the corpse was deleted...
    assert "marker" not in core.pods_named[name]  # ...and a freshly composed pod replaced it
    assert "spec" in core.pods_named[name]
    assert metadata_store.read(RETRY_ENV).issues == []  # the env left `error`


def test_a_start_whose_corpse_will_not_die_records_an_honest_error(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-27c, end to end: the same Retry against a corpse — but this time the delete does not take.
    # The bring-up fails (as it must: no pod was created), and the account of WHY says the
    # controller deleted the pod and the pod did not go. It does NOT say the pod "already exists":
    # the controller had just deleted it, and that sentence is the lie this test exists to prevent.
    # Since slice 111 that account is the log's, not the card's — the catch-all arm records prose
    # curated for the operator and no exception text at all.
    monkeypatch.setattr(k8s_module, "POD_DELETE_WAIT_SECONDS", 0.0)  # the wait gives up at once
    core = FakeCoreV1(linger_delete_polls=99)  # ...against a delete that never clears
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, RETRY_ENV, RETRY_REPO, op=EnvOp.start, manifest=RETRY_MANIFEST)
    metadata_store.append_issue(
        RETRY_ENV, EnvIssue(severity=IssueSeverity.error, title="pod evicted", time=now())
    )
    name = naming.pod_name(RETRY_ENV)
    core.pods_named[name] = {
        "metadata": {"name": name},
        "status": {"phase": "Failed", "reason": "Evicted"},
        "marker": "corpse",
    }

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        context.env_service.start(RETRY_ENV)

    assert ("pod", name) in core.deleted  # the controller deleted the corpse...
    assert core.pods_named[name]["marker"] == "corpse"  # ...it stayed, so nothing replaced it
    # The logged failure, taken as the exception the arm caught rather than as the whole formatted
    # record: the chained 409 rides the traceback as deliberate diagnostic context, so it is the
    # controller's OWN sentence that must not claim the pod still exists.
    failures = [r for r in caplog.records if r.exc_info is not None]
    assert len(failures) == 1
    logged = str(failures[0].exc_info[1])
    assert "already exists" not in logged  # the sentence this task removes
    assert "the controller deleted it" in logged  # the sentence it replaces it with
    assert "never created" in logged
    recorded = metadata_store.read(RETRY_ENV).latest_error
    assert recorded.title == "environment bring-up failed"
    assert recorded.detail == _BRING_UP_FAILED_DETAIL  # the curated prose, not the chained 409
    assert context.store.get(RETRY_ENV).status is EnvStatus.error  # and the env stays `error`


# --- create_service reconcile-in-place (slice 023, D8) ---------------------------------

SVC_NEW = {
    "metadata": {"name": "env-svc", "annotations": {"dns.example.test/hostname": "env-svc.home"}},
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
        "metadata": {"name": "env-svc", "annotations": {"dns.example.test/hostname": "old.home"}},
        "spec": {
            "type": "LoadBalancer",
            "clusterIP": "10.96.0.7",
            "clusterIPs": ["10.96.0.7"],
            "ports": [{"name": "old", "port": 1234, "targetPort": 1234, "protocol": "TCP"}],
        },
        "status": {"loadBalancer": {"ingress": [{"ip": "10.2.1.42"}]}},
    }

    composed = {
        "metadata": {
            "name": "env-svc",
            "annotations": {"dns.example.test/hostname": "env-svc.envs.example.test"},
        },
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
    # Slice 201: the composed exposure annotations are re-stamped too, so a changed suffix or
    # template reaches a running env instead of staying frozen at creation.
    assert reconciled["metadata"]["annotations"] == {
        "dns.example.test/hostname": "env-svc.envs.example.test"
    }
    assert ("service", "env-svc") not in core.deleted  # no delete-and-recreate


def test_create_service_annotation_write_is_a_merge() -> None:
    # Slice 201: another writer's annotation on the live object survives the re-stamp. On prd every
    # env LoadBalancer Service carries MetalLB's ``metallb.io/ip-allocated-from-pool`` beside the
    # controller's own key, and a wholesale write would strip it on every reconcile.
    core = FakeCoreV1()
    core.services_named["env-svc"] = {
        "metadata": {
            "name": "env-svc",
            "annotations": {
                "metallb.io/ip-allocated-from-pool": "envs",
                "dns.example.test/hostname": "old.home",
            },
        },
        "spec": {"type": "LoadBalancer", "ports": []},
    }

    K8sClient("ns", core, None).create_service(SVC_NEW)

    assert core.services_named["env-svc"]["metadata"]["annotations"] == {
        "metallb.io/ip-allocated-from-pool": "envs",  # not the controller's to remove
        "dns.example.test/hostname": "env-svc.home",  # the composed value wins
    }


def test_connect_builds_the_two_api_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    # connect() builds CoreV1 and the CustomObjects client (the metrics.k8s.io reads, slice 086)
    # from ONE ApiClient. A full live call needs a cluster (LV-01); here we monkeypatch
    # kubernetes.client/config and assert both attributes are constructed from the same ApiClient
    # instance.
    import sys
    import types

    api_clients: list[Any] = []

    class FakeApiClient:
        def __init__(self, _cfg: Any) -> None:
            api_clients.append(self)

    class FakeCoreV1Api:
        def __init__(self, api_client: Any) -> None:
            self.api_client = api_client

    class FakeCustomObjectsApi:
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
        CustomObjectsApi=FakeCustomObjectsApi,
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
    assert isinstance(client.metrics_v1, FakeCustomObjectsApi)
    # both built from the SAME ApiClient
    assert len(api_clients) == 1
    assert client.core_v1.api_client is api_clients[0]
    assert client.metrics_v1.api_client is api_clients[0]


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
                "nginx.webathome.org/server-name": naming.offload_host(
                    env_id, port_name, dns_suffix="home"
                ),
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


def test_reconcile_front_services_annotation_write_is_a_merge() -> None:
    # Slice 201: the front-Service write is a merge too — an annotation the controller does not
    # configure (an edge controller's own status stamp, say) survives every reconcile.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    name = naming.front_service_name(ENV_A, "web")
    existing = _front_body(ENV_A, "web", 5000)
    existing["metadata"]["annotations"]["edge.example.test/last-applied"] = "2026-09-03"
    core.services_named[name] = existing

    k8s.reconcile_front_services(ENV_A, [_front_body(ENV_A, "web", 9090)])

    annotations = core.services_named[name]["metadata"]["annotations"]
    assert annotations["edge.example.test/last-applied"] == "2026-09-03"
    assert annotations["nginx.webathome.org/target-port"] == "9090"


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
        "metadata": {
            "name": ENV_A,
            "labels": {"homelab.local/env-id": ENV_A, "app.kubernetes.io/managed-by": "kubecoder"},
        },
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
    k8s.reconcile_front_services(
        ENV_A, [_front_body(ENV_A, "web", 5000), _front_body(ENV_A, "api", 8080)]
    )
    k8s.delete_front_services(ENV_A)
    assert k8s.list_front_services(ENV_A) == []


# --- imperative request timeout (#85; TS-04) -------------------------------------------


class _CapturingCore:
    """A CoreV1 stand-in that records the kwargs each underlying method received, so a test can
    assert the single timeout seam reaches a representative READ and a representative WRITE
    (mirrors FakeStream.stream_kwargs in test_watch.py)."""

    def __init__(self) -> None:
        self.kwargs: dict[str, dict[str, Any]] = {}

    def list_namespaced_pod(self, _ns: str, **kwargs: Any) -> Any:
        self.kwargs["list_namespaced_pod"] = kwargs
        return SimpleNamespace(items=[])

    def read_namespaced_service(self, name: str, _ns: str, **kwargs: Any) -> Any:
        # create_service reads first (get_service → _get) to decide create-vs-replace; a 404 routes
        # it to the create branch below.
        self.kwargs["read_namespaced_service"] = kwargs
        raise _api_exception(404)

    def create_namespaced_service(self, _ns: str, body: Any, **kwargs: Any) -> Any:
        self.kwargs["create_namespaced_service"] = kwargs
        return body

    def delete_namespaced_pod(self, name: str, _ns: str, **kwargs: Any) -> Any:
        self.kwargs["delete_namespaced_pod"] = kwargs
        return SimpleNamespace()


def test_imperative_read_carries_request_timeout() -> None:
    # CT-05 (TS-04-01): a representative READ (list_pods → list_namespaced_pod) passes the chosen
    # _request_timeout to the underlying client method.
    core = _CapturingCore()
    K8sClient("ns", core, None).list_pods()
    assert (
        core.kwargs["list_namespaced_pod"]["_request_timeout"] == IMPERATIVE_REQUEST_TIMEOUT_SECONDS
    )


def test_imperative_timeout_constant_is_positive_and_below_watch() -> None:
    # CT-06 (TS-04-02): the constant is a positive value strictly less than WATCH_TIMEOUT_SECONDS.
    assert IMPERATIVE_REQUEST_TIMEOUT_SECONDS > 0
    assert IMPERATIVE_REQUEST_TIMEOUT_SECONDS < WATCH_TIMEOUT_SECONDS


def test_single_seam_times_both_read_and_write_paths() -> None:
    # CT-07 (TS-04-03): the single seam covers BOTH a read (list_pods) and a write (create_service,
    # create-when-absent branch) — no untimed imperative path, no dual timed/untimed path.
    core = _CapturingCore()
    client = K8sClient("ns", core, None)

    client.list_pods()
    client.create_service(SVC_NEW)

    assert (
        core.kwargs["list_namespaced_pod"]["_request_timeout"] == IMPERATIVE_REQUEST_TIMEOUT_SECONDS
    )
    # the read-modify-write's read (get_service → _get) and the create both carry the timeout
    assert (
        core.kwargs["read_namespaced_service"]["_request_timeout"]
        == IMPERATIVE_REQUEST_TIMEOUT_SECONDS
    )
    assert (
        core.kwargs["create_namespaced_service"]["_request_timeout"]
        == IMPERATIVE_REQUEST_TIMEOUT_SECONDS
    )


def test_force_delete_pod_passes_zero_grace_and_timeout() -> None:
    # slice 051 (CT-01/CT-06): force_delete_pod issues a zero-grace deletion AND carries the
    # single-seam request timeout — the forced path keeps the same deadline guarantee as the
    # graceful one, differing only by grace_period_seconds=0.
    core = _CapturingCore()
    K8sClient("ns", core, None).force_delete_pod("env-pod")
    kwargs = core.kwargs["delete_namespaced_pod"]
    assert kwargs["grace_period_seconds"] == 0
    assert kwargs["_request_timeout"] == IMPERATIVE_REQUEST_TIMEOUT_SECONDS


def test_delete_pod_passes_no_grace_option() -> None:
    # slice 051 (CT-06): the graceful delete_pod stays unchanged for stop/teardown — it passes no
    # grace_period_seconds, so the forced deletion is the sole difference. (delete_pod's timed-seam
    # invariant is proven by the whole-surface sweep + single-seam test.)
    core = _CapturingCore()
    K8sClient("ns", core, None).delete_pod("env-pod")
    assert "grace_period_seconds" not in core.kwargs["delete_namespaced_pod"]


# --- whole-surface seam guard (#85; CT-07 invariant) -----------------------------------


class _ConflictingCore(FakeCoreV1):
    """A ``FakeCoreV1`` whose configmap/secret create raises a plain AlreadyExists 409 when the
    named object already exists (the shared fake silently overwrites). This drives the
    ``_create_or_replace`` 409→replace branch for the ``apply_*`` CoreV1 methods, so the
    whole-surface seam guard exercises (and records the timeout on) both branches."""

    def create_namespaced_config_map(self, _ns: str, body: Any, **_kw: Any) -> Any:
        if body["metadata"]["name"] in self.config_maps:
            raise _api_exception(409, body="already exists")
        return super().create_namespaced_config_map(_ns, body, **_kw)

    def create_namespaced_secret(self, _ns: str, body: Any, **_kw: Any) -> Any:
        if body["metadata"]["name"] in self.secrets:
            raise _api_exception(409, body="already exists")
        return super().create_namespaced_secret(_ns, body, **_kw)

    def replace_namespaced_secret(self, name: str, _ns: str, body: Any, **_kw: Any) -> Any:
        # The shared fake's replace delegates to create_namespaced_secret, which would now hit the
        # AlreadyExists guard above (the secret already exists on the replace path). Record the
        # replace directly instead of routing back through the conflicting create.
        self.secrets[name] = SimpleNamespace(data={})
        return body


class _RecordingFake:
    """Wraps a real ``FakeCoreV1``/``FakeMetricsV1`` (so every create/replace/read/delete branch
    behaves exactly as in production — 404s, terminating-pod linger, selector filtering, the
    create-or-replace 409) while RECORDING every ``_request_timeout`` an underlying client method
    actually received. The recording list is shared across both proxies so one assertion can sweep
    every imperative call regardless of which client it landed on. Mirrors
    FakeStream.stream_kwargs in test_watch.py, generalised to every method."""

    def __init__(self, delegate: Any, recorded: list[tuple[str, Any]]) -> None:
        self._delegate = delegate
        self._recorded = recorded

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._delegate, name)
        if not callable(attr):
            return attr

        def recording(*args: Any, **kwargs: Any) -> Any:
            # Record the deadline kwarg the K8sClient passed (None when it was omitted, which is
            # what makes a dropped ``**self._timeout()`` fail the assertion below).
            self._recorded.append((name, kwargs.get("_request_timeout")))
            return attr(*args, **kwargs)

        return recording


def test_every_imperative_method_carries_request_timeout() -> None:
    # CT-07 invariant guard: drive a representative call into EVERY imperative public method of
    # K8sClient against a recording fake, then assert EVERY underlying client call recorded
    # ``_request_timeout == IMPERATIVE_REQUEST_TIMEOUT_SECONDS``. Because the seam is single-source
    # (k8s.py:_timeout), dropping ``**self._timeout()`` from ANY one site (a delete_*, an apply_*
    # branch, a list, a get) makes that site's recorded value None and fails this test — closing
    # the gap the representative-call tests above leave open. Deterministic + offline: it reuses
    # the shared FakeCoreV1/FakeMetricsV1 state machinery through a kwargs-recording proxy. The two
    # metrics reads are swept here too: they SWALLOW their failures, so nothing else in the suite
    # would notice a dropped deadline on a read whose whole point is not to hang.
    recorded: list[tuple[str, Any]] = []
    core_state = _ConflictingCore()
    core = _RecordingFake(core_state, recorded)
    metrics = _RecordingFake(FakeMetricsV1(), recorded)
    client = K8sClient("ns", core, metrics, sleep=lambda _s: None)

    env_id = "env-seam01"

    # --- reads: list_pods, ping (both → list_namespaced_pod), list_services, list_front_services,
    #     read_node, list_nodes, get_pod (404), get_service (404), get_secret (404).
    client.list_pods()
    client.ping()
    client.list_services()
    client.list_front_services(env_id)
    client.read_node("srvk8s4")
    client.list_nodes()
    client.get_pod("absent")  # 404 → None (still issues the timed read)
    client.get_service("absent")
    client.get_secret("absent")

    # --- the two tolerant metrics.k8s.io reads (slice 086): absent-tolerant, but never untimed.
    client.read_node_memory_usage("srvk8s4")
    client.list_pod_memory_usage()

    # --- the two apply_* : drive BOTH the create branch (first call) and the 409→replace branch
    #     (second call, the object now exists). _create_or_replace times both branches.
    for body, apply_once in (
        ({"metadata": {"name": "cm-x"}}, client.apply_config_map),
        ({"metadata": {"name": "sec-x"}}, client.apply_secret),
    ):
        apply_once(body)  # create
        apply_once(body)  # 409 → replace

    # --- create_service: create-when-absent branch then the reconcile-replace branch.
    client.create_service(SVC_NEW)  # absent → create
    client.create_service(SVC_NEW)  # present → read-modify-write replace

    # --- reconcile_front_services: create (from empty) + replace (in place) + straggler delete.
    front_a = _front_body(env_id, "web", 5000)
    front_b = _front_body(env_id, "api", 8080)
    client.reconcile_front_services(env_id, [front_a, front_b])  # both created
    changed_a = _front_body(env_id, "web", 9090)
    # A replaced in place, B deleted as a straggler.
    client.reconcile_front_services(env_id, [changed_a])

    # --- create_pod: first-attempt create reaching create_namespaced_pod (the terminating-pod
    #     recreate branch is exercised by the linger tests; here we confirm the first attempt is
    #     timed).
    client.create_pod({"metadata": {"name": "pod-x"}})

    # --- the delete_* (404-tolerant; here the objects mostly exist from the writes above).
    #     force_delete_pod (slice 051) shares delete_namespaced_pod with delete_pod, so it must
    #     carry the seam timeout too — drive it so a dropped **self._timeout() on the forced path
    #     trips this sweep.
    client.force_delete_pod("pod-x")
    client.delete_pod("pod-x")
    client.delete_service(SVC_NEW["metadata"]["name"])
    client.delete_secret("sec-x")
    client.delete_config_map("cm-x")
    client.delete_front_services(env_id)  # marker-scoped: deletes the remaining front Service(s)

    # Every recorded underlying call must have carried the single-seam deadline. A dropped kwarg on
    # ANY site records None here and trips this assertion (naming the offending method).
    untimed = [name for name, timeout in recorded if timeout != IMPERATIVE_REQUEST_TIMEOUT_SECONDS]
    assert untimed == [], f"untimed imperative call(s): {untimed}"

    # Sanity: the sweep actually reached the breadth of the surface (every distinct underlying
    # client method we expect, so the test is not vacuously green on an empty recording).
    methods = {name for name, _ in recorded}
    assert methods == {
        "list_namespaced_pod",
        "list_namespaced_service",
        "read_node",
        "list_node",
        "read_namespaced_pod",
        "read_namespaced_service",
        "read_namespaced_secret",
        "create_namespaced_config_map",
        "replace_namespaced_config_map",
        "create_namespaced_secret",
        "replace_namespaced_secret",
        "create_namespaced_service",
        "replace_namespaced_service",
        "create_namespaced_pod",
        "delete_namespaced_pod",
        "delete_namespaced_service",
        "delete_namespaced_secret",
        "delete_namespaced_config_map",
        "get_cluster_custom_object",
        "list_namespaced_custom_object",
    }


# --- every mutating operation logs one line (slice 082, CT-34..CT-36) -------------------
#
# "Very little controller logging — nothing of the Kubernetes API operations; hard to diagnose."
# When a pod vanishes on prd the log must answer **"did the controller delete it?"**, so every
# mutation through this seam — the only place that touches the `kubernetes` client — leaves exactly
# ONE line naming the kind, the object name and the outcome, from one settled vocabulary. The reads
# that *decide* a branch log too (`create_pod`'s classify, `wait_for_pod_gone`'s poll); the routine
# ones stay silent.
#
# The assertions run against the captured RECORDS, never against ruff: the rule set does not carry
# the `G` (logging-format) family, so the lazy-%s contract is proved by `record.args` being there
# while `record.msg` still holds its placeholders (an f-string would leave `args` empty).

K8S_LOGGER = "kubecoder_controller.k8s"
_MUTATION_MSG = "k8s %s %s: %s"  # the ONE message shape every mutating operation logs through


def _ops(caplog: pytest.LogCaptureFixture) -> list[tuple[Any, ...]]:
    """Every MUTATION record, as the ``(kind, name, outcome)`` the call deferred to the logger. It
    reads the args rather than the formatted string on purpose: that is what pins the lazy-%s rule
    (CT-36), and it keeps a read line from ever being mistaken for a mutation line."""
    return [r.args for r in caplog.records if r.msg == _MUTATION_MSG]


def _livenesses(caplog: pytest.LogCaptureFixture) -> list[PodLiveness]:
    """Every `PodLiveness` any line deferred to the logger — the read outcomes, as logged."""
    return [a for r in caplog.records for a in (r.args or ()) if isinstance(a, PodLiveness)]


class _ClearingCore:
    """A CoreV1 stand-in whose same-named pod holds the name at the create (a plain AlreadyExists
    409) and is **gone by the next read** — it finished terminating, or raced away entirely. Seeded
    with the object the classify read sees (``None`` → a 404 → the `absent` classification), which
    is what makes the two silent-until-now outcomes of `create_pod`'s read drivable."""

    def __init__(self, first_read: Any) -> None:
        self.first_read = first_read
        self.creates = 0
        self.reads = 0

    def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
        self.creates += 1
        if self.creates == 1:
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted
        return body

    def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.reads += 1
        if self.reads == 1 and self.first_read is not None:
            return self.first_read
        raise _api_exception(404)


def test_every_create_logs_its_kind_name_and_outcome(caplog: pytest.LogCaptureFixture) -> None:
    # CT-34: one line per mutating operation, for every kind the controller creates — and the
    # Secret's line carries its NAME and nothing else (never its data).
    core = FakeCoreV1()
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.apply_config_map({"metadata": {"name": "cm-x"}})
        client.apply_secret({"metadata": {"name": "sec-x"}, "stringData": {"TOKEN": "s3cret"}})
        client.create_service(SVC_NEW)
        client.create_pod(POD)

    assert _ops(caplog) == [
        ("configmap", "cm-x", "created"),
        ("secret", "sec-x", "created"),
        ("service", "env-svc", "created"),
        ("pod", "env-pod", "created"),
    ]
    assert len(caplog.records) == 4  # one line each — nothing else on the happy path
    assert not [r for r in caplog.records if "s3cret" in r.getMessage()]  # never the data


def test_every_replace_logs_the_replaced_outcome(caplog: pytest.LogCaptureFixture) -> None:
    # CT-34: the 409 → replace-in-place branch of every apply_* (the conflicting fake raises a plain
    # AlreadyExists on the second create), plus create_service's read-modify-write reconcile.
    core = _ConflictingCore()
    client = K8sClient("ns", core, None, sleep=lambda _s: None)
    for body, apply_once in (
        ({"metadata": {"name": "cm-x"}}, client.apply_config_map),
        ({"metadata": {"name": "sec-x"}}, client.apply_secret),
    ):
        apply_once(body)  # the create — logged, and not what this test is about
    client.create_service(SVC_NEW)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.apply_config_map({"metadata": {"name": "cm-x"}})
        client.apply_secret({"metadata": {"name": "sec-x"}})
        client.create_service(SVC_NEW)  # present → reconciled in place

    kinds_and_outcomes = [(kind, outcome) for kind, _name, outcome in _ops(caplog)]
    assert kinds_and_outcomes[:2] == [("configmap", "replaced"), ("secret", "replaced")]
    kind, name, outcome = _ops(caplog)[2]
    assert (kind, name) == ("service", "env-svc")
    assert outcome.startswith("replaced")  # …and it says the identity was preserved
    assert len(caplog.records) == 3


def test_delete_logs_deleted_and_a_404_delete_says_it_was_already_gone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34: a delete that removed the object says `deleted`; the 404-tolerant branch says
    # `not-found (already gone)`. A line claiming "deleted" for an object this controller never
    # removed would be a lie — and precisely the lie an incident log must not tell.
    class Core(FakeCoreV1):
        def delete_namespaced_config_map(self, name: str, _ns: str, **_kw: Any) -> Any:
            raise _api_exception(404)

    core = Core()
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    client = K8sClient("ns", core, None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.delete_pod("env-pod")
        client.delete_config_map("env-cfg")  # always 404s

    assert _ops(caplog) == [
        ("pod", "env-pod", "deleted"),
        ("configmap", "env-cfg", "not-found (already gone)"),
    ]


def test_a_live_same_named_pod_logs_the_no_op_and_nothing_else(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34/CT-35: the already-exists-LIVE outcome — the D7 success no-op. ONE line, and it names
    # both what the read found and what the seam did (nothing).
    core = FakeCoreV1()
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}, "status": {"phase": "Running"}}
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    assert _ops(caplog) == [
        ("pod", "env-pod", "already-exists-live → no-op (the pod is left in place)")
    ]
    assert len(caplog.records) == 1


def test_the_corpse_replace_leaves_the_whole_trace(caplog: pytest.LogCaptureFixture) -> None:
    # CT-34/CT-35, the trace the operator actually wants: *classified dead → deleted → waited →
    # created*. TWO of those four are mutating operations (the delete and the create) and they are
    # the two mutation lines; the others are read #3 (the classify) and read #4 (the wait, which
    # after a delete really does poll). "One line per mutating operation" is a rule about mutations,
    # not a budget for the path — so the count assertion is scoped to the mutation records.
    core = FakeCoreV1(linger_delete_polls=2)  # the deleted corpse lingers for one poll
    core.pods_named["env-pod"] = dict(CORPSE)
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    assert _ops(caplog) == [
        ("pod", "env-pod", "deleted"),
        ("pod", "env-pod", "already-exists-dead → deleted + created"),
    ]
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 4  # classify, delete, wait, create
    assert caplog.records[0].levelno == logging.WARNING  # the classify: a pod is about to be killed
    assert PodLiveness.failed in _livenesses(caplog)  # …and it says what the read found
    assert "poll" in messages[2]  # read #4: how long the corpse took to go


def test_a_terminating_same_named_pod_logs_the_wait_then_the_create(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34: the object-being-deleted 409 (the restart racing the old pod's grace period).
    # It is a CREATE outcome, not a read: the wait logs that it had to poll, and the create logs
    # `already-exists-terminating → waited, then created`.
    core = FakeCoreV1(linger_delete_polls=2)
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    core.delete_namespaced_pod("env-pod", "ns")  # someone else's delete — not through the client
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "recreated"})

    assert _ops(caplog) == [("pod", "env-pod", "already-exists-terminating → waited, then created")]
    assert len(caplog.records) == 2  # the wait (it polled) + the create
    assert "poll" in caplog.records[0].getMessage()


@pytest.mark.parametrize(
    ("first_read", "expected", "outcome"),
    [
        (
            TERMINATING_POD,
            PodLiveness.terminating,
            "already-exists-terminating → waited, then created",
        ),
        # `absent`: the 409'd pod raced away between the create and the read. Nothing was deleted
        # and nothing was waited for — the name was already free — so the outcome may NOT borrow
        # the terminating one's sentence. "Each line reports what actually happened" (CT-34) cuts
        # both ways: a wait that never ran is as false a claim as a delete that never happened.
        (None, PodLiveness.absent, "already-exists-absent → the name was already free; created"),
    ],
)
def test_the_two_silent_outcomes_of_the_existing_pod_read_now_log(
    first_read: Any,
    expected: PodLiveness,
    outcome: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35, the genuine gap: task 05 logged the read's `alive` and `failed` outcomes and said
    # nothing at all when it read `terminating` or `absent` — the code fell straight through to the
    # wait. All four outcomes of the read that decides whether a pod is destroyed are logged now,
    # and each ends in the outcome that actually occurred.
    core = _ClearingCore(first_read)
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.create_pod(POD)

    assert _livenesses(caplog) == [expected]  # the read's outcome, named
    assert _ops(caplog) == [("pod", "env-pod", outcome)]


def test_a_kill_is_not_logged_as_an_ordinary_delete(caplog: pytest.LogCaptureFixture) -> None:
    # The seam's question is "did the controller delete that pod?" — and a Kill (the zero-grace
    # escape hatch, slice 051) and a Stop are very different answers to it: one destroys the pod
    # where it stands, truncating whatever the worker was writing. They may not read the same.
    core = FakeCoreV1()
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    core.pods_named["other-pod"] = {"metadata": {"name": "other-pod"}}
    client = K8sClient("ns", core, None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.force_delete_pod("env-pod")
        client.delete_pod("other-pod")

    assert _ops(caplog) == [
        ("pod", "env-pod", "force-deleted (zero grace)"),
        ("pod", "other-pod", "deleted"),
    ]
    assert core.pod_delete_kwargs["env-pod"]["grace_period_seconds"] == 0  # …and it really was one


def test_the_dead_not_gone_failure_names_the_delete_the_controller_made(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34, the incident this whole slice exists for: the controller destroyed a pod and put
    # nothing back. It must be the loudest thing in the file, it must never claim `created`, and it
    # must say — in the log, exactly as `PodNameStillTaken` says it on the error card — that THE
    # CONTROLLER deleted the pod.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])
    core = FakeCoreV1(linger_delete_polls=99)  # the deleted corpse never clears
    core.pods_named["env-pod"] = dict(CORPSE)
    client = K8sClient("ns", core, None, clock=lambda: next(clock), sleep=lambda _s: None)

    with (
        caplog.at_level(logging.INFO, logger=K8S_LOGGER),
        pytest.raises(PodNameStillTaken),
    ):
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})

    failures = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(failures) == 1
    message = failures[0].getMessage()
    assert "already-exists-dead-not-gone" in message  # the outcome, by its settled name
    assert "the controller deleted it" in message  # …and what that means, in words
    assert "no pod was created" in message
    assert ("pod", "env-pod", "deleted") in _ops(caplog)  # the delete happened — and is logged
    assert not [op for op in _ops(caplog) if op[2] == "created"]  # the create never did


def test_the_terminating_not_gone_failure_claims_no_delete_it_never_made(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34, the OTHER failure — and it is not the same incident. The pod read `terminating` (it is
    # going away under someone else's hand), so the controller deleted NOTHING and only waited.
    # Collapsing the two into one "create_pod gave up" line throws away exactly the bit 05a split
    # the error text for, and would leave the log contradicting the card beside it.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return TERMINATING_POD  # on its way out, and it never actually goes

        def delete_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            raise AssertionError("a terminating pod is not the controller's to delete")

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)

    with (
        caplog.at_level(logging.INFO, logger=K8S_LOGGER),
        pytest.raises(PodNameStillTaken),
    ):
        client.create_pod(POD)

    failures = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(failures) == 1
    message = failures[0].getMessage()
    assert "already-exists-terminating-not-gone" in message  # the OTHER outcome, told apart
    assert "the controller deleted nothing" in message
    assert "the controller deleted it" not in message  # never credit a delete that never happened
    # CT-34b: this path DID classify the pod, so its line may say so — the read really happened, and
    # that is what tells it apart from the being-deleted 409's give-up (which takes no read at all).
    assert re.search(r"\bread\b", message)
    assert PodLiveness.terminating in failures[0].args  # …and what the read found, in the args
    assert not _ops(caplog)  # nothing was deleted and nothing created — no mutation line at all


def test_the_being_deleted_409_give_up_logs_the_terminating_not_gone_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34: the object-being-deleted 409 that never clears. The controller touched nothing here
    # either, so it is the same failure outcome — and the raw 409 still re-raises unchanged (slice
    # 006 LV-01, #67): this task logs the outcome and changes no behaviour.
    #
    # CT-34a: and this branch takes NO classify — only the 409's body spoke. The load-bearing half
    # ("the controller deleted nothing") is the same as its read-it-terminating sibling's, but the
    # line may not attribute a read that never happened: in the one module whose currency is that
    # its lines say exactly what the controller did, a `PodLiveness` handed in as a message selector
    # is not something that was read.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
            raise _api_exception(409, body='object is being deleted: pods "env-pod" already exists')

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return POD  # always present (stuck Terminating)

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER), pytest.raises(Exception) as caught:
        client.create_pod(POD)

    assert caught.value.status == 409  # the raw 409 still propagates, untouched
    failures = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(failures) == 1
    message = failures[0].getMessage()
    assert "already-exists-terminating-not-gone" in message  # the settled outcome name — unchanged
    assert "the controller deleted nothing" in message  # …and the half that answers the question
    assert not re.search(r"\bread\b", message)  # nothing was read here, so nothing is claimed read
    assert "classif" not in message.lower()
    assert not any(isinstance(arg, PodLiveness) for arg in failures[0].args)  # no verdict, either
    assert not _ops(caplog)


def test_reconcile_front_services_logs_per_object_and_no_aggregate_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-34: the per-object lines REPLACE the aggregate summary — the straggler deletes already log
    # through `delete_service`, so a summary on top would say the same thing twice and still not
    # name the objects. No read is taken on this path, so the record count is exactly the operation
    # count.
    core = FakeCoreV1()
    k8s = K8sClient("ns", core, None)
    svc_a = _front_body(ENV_A, "web", 5000)
    svc_b = _front_body(ENV_A, "api", 8080)
    name_a = svc_a["metadata"]["name"]
    name_b = svc_b["metadata"]["name"]

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        k8s.reconcile_front_services(ENV_A, [svc_a, svc_b])

    assert _ops(caplog) == [("service", name_a, "created"), ("service", name_b, "created")]
    assert len(caplog.records) == 2  # two operations, two lines — and no summary
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        k8s.reconcile_front_services(ENV_A, [_front_body(ENV_A, "web", 9090)])

    kinds_names = [(kind, name) for kind, name, _outcome in _ops(caplog)]
    outcomes = [outcome for _kind, _name, outcome in _ops(caplog)]
    assert kinds_names == [("service", name_a), ("service", name_b)]
    assert outcomes[0].startswith("replaced") and outcomes[1] == "deleted"
    assert len(caplog.records) == 2


def test_a_wait_that_polled_logs_and_an_instant_one_does_not(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35, read #4: a wait that had to POLL is itself the diagnostic signal (how long the pod took
    # to go). A wait whose pod was already gone polls nothing and says nothing.
    core = FakeCoreV1(linger_delete_polls=2)
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    core.delete_namespaced_pod("env-pod", "ns")
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        assert client.wait_for_pod_gone("env-pod") is True

    assert len(caplog.records) == 1
    assert "poll" in caplog.records[0].getMessage()
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        assert client.wait_for_pod_gone("env-pod") is True  # already gone — nothing to wait for

    assert caplog.records == []


def test_the_give_up_line_stays_neutral_about_who_deleted_the_pod(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35, read #4: `wait_for_pod_gone` fires on BOTH failure paths — the one where the controller
    # deleted the pod and the one where it did not — and it cannot tell them apart (the caller holds
    # the flag). So its line says only what it knows: the pod is still there and the wait is over.
    # Naming a delete here would re-make in the log exactly the mistake 05a took out of the error
    # text. Teardown calls this too, with no create_pod in sight.
    clock = iter([0.0, POD_DELETE_WAIT_SECONDS + 1.0])

    class Core:
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return {"metadata": {"name": name}}  # always present (stuck Terminating)

    client = K8sClient("ns", Core(), None, clock=lambda: next(clock), sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        assert client.wait_for_pod_gone("env-pod") is False

    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "giving up on the wait" in message
    assert "delet" not in message.lower()  # it does not know, so it does not say


def test_the_routine_reads_stay_silent(caplog: pytest.LogCaptureFixture) -> None:
    # CT-35: the watch is the system's record of what EXISTS; this seam's job is to record what the
    # controller DID. So the list_* reads, `ping`, and `_get`'s happy path emit nothing. (`_get` is
    # also `get_pod`'s seam — and `get_pod` is exactly where a blanket "a get that finds its object
    # is silent" assertion would go wrong: the pod-alive stamp and the departure detector both issue
    # one and both MUST log. The noise lives at those call sites, in their own modules; the seam
    # itself is silent, which is what this pins.)
    core = FakeCoreV1()
    core.services_named["env-svc"] = dict(SVC_NEW)
    core.pods_named["env-pod"] = {"metadata": {"name": "env-pod"}}
    client = K8sClient("ns", core, None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.list_pods()
        client.list_services()
        client.list_front_services("env-aaa111")
        client.list_nodes()
        client.read_node("srvk8s4")
        client.ping()
        assert client.get_service("env-svc") is not None  # _get's happy path…
        assert client.get_secret("absent") is None  # …and its 404-tolerant one
        assert client.get_pod("env-pod") is not None  # the seam itself never logs

    assert caplog.records == []


def test_the_lines_come_from_the_module_logger_and_defer_their_args(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-36: stdlib logging, the module's own logger, `%`-style LAZY args — no f-strings (which
    # would leave `record.args` empty), no structured-logging framework, no new dependency. `ruff`
    # cannot enforce this (the `G` family is not in the selected rule set), so it is proved against
    # the records themselves.
    core = FakeCoreV1(linger_delete_polls=2)
    core.pods_named["env-pod"] = dict(CORPSE)
    client = K8sClient("ns", core, None, sleep=lambda _s: None)

    with caplog.at_level(logging.INFO, logger=K8S_LOGGER):
        client.apply_config_map({"metadata": {"name": "cm-x"}})
        client.create_pod({"metadata": {"name": "env-pod"}, "marker": "new"})  # the corpse replace
        client.delete_service("env-svc")

    assert caplog.records  # not vacuously green
    for record in caplog.records:
        assert record.name == K8S_LOGGER  # the module's stdlib logger, no custom names
        assert record.args, f"{record.msg!r} formatted eagerly — an f-string, not lazy args"
        assert "%" in record.msg  # the placeholders survive into the record


# --- the metrics.k8s.io reads (slice 086) ----------------------------------------------
#
# The capacity view has to report REAL memory usage, so the wrapper grew two reads against the
# aggregated metrics API: the named node's NodeMetrics and the namespace's PodMetrics. They are the
# module's only TOLERANT reads — every failure yields *absent* (None), never an exception — and the
# unavailable case is the DAY-ONE state, not an edge: the chart's RBAC grant 403s until it is
# deployed, and this cluster's `v1beta1.metrics.k8s.io` flaps. So the failure modes below carry the
# same weight as the happy paths.

METRICS_403 = "the chart's RBAC grant is not deployed yet"
METRICS_404 = "no v1beta1.metrics.k8s.io APIService is registered"
METRICS_503 = "the APIService is flapping (k8s-dqlite watch-cache freeze)"


def _metrics_client(metrics: FakeMetricsV1) -> K8sClient:
    return K8sClient("kubecoder-prd", FakeCoreV1(), metrics)


def test_node_memory_usage_reads_the_seeded_sample() -> None:
    # The node tier: the named node's usage quantity comes back parsed to bytes. metrics-server
    # reports memory in Ki, so the Ki string is what the fake serves and what parse_quantity eats.
    client = _metrics_client(FakeMetricsV1(node_usage={"srvk8s4": "2867136Ki"}))

    assert client.read_node_memory_usage("srvk8s4") == 2867136 * 1024


def test_node_memory_usage_is_absent_for_a_node_with_no_sample() -> None:
    # A node the metrics API reports no sample for comes back 404. That is *absent*, not an
    # exception and not zero — the node exists, its usage is simply unknown.
    client = _metrics_client(FakeMetricsV1(node_usage={"srvk8s4": "2Gi"}))

    assert client.read_node_memory_usage("srvk8s9") is None


def test_pod_memory_usage_sums_each_pod_over_its_containers() -> None:
    # The pod tier: a PodMetrics object carries no pod-level total, so a pod's usage is the sum over
    # its containers — a multi-container env pod (dev + a service sidecar) must not report only its
    # first container.
    client = _metrics_client(
        FakeMetricsV1(pod_usage={"proj-abc123": ["512Mi", "256Mi"], "proj-def456": ["1Gi"]})
    )

    assert client.list_pod_memory_usage() == {
        "proj-abc123": 768 * 1024**2,
        "proj-def456": 1024**3,
    }


def test_a_pod_with_no_sample_is_absent_from_an_available_result() -> None:
    # Absence has two levels and they are different answers: a pod the metrics API has not scraped
    # is simply missing from the mapping, while an unavailable read is None as a WHOLE (below). An
    # empty-but-present result is "nothing scraped yet", not "there is no metrics API".
    client = _metrics_client(FakeMetricsV1(pod_usage={"proj-abc123": ["512Mi"]}))

    usage = client.list_pod_memory_usage()

    assert usage == {"proj-abc123": 512 * 1024**2}
    assert usage is not None and "proj-def456" not in usage


def test_an_empty_namespace_reads_as_an_available_empty_mapping() -> None:
    # The zero/absent distinction at the other end: a namespace whose pods have no samples reads as
    # an empty mapping (the API answered), never as None (the API did not).
    client = _metrics_client(FakeMetricsV1(pod_usage={}))

    assert client.list_pod_memory_usage() == {}


@pytest.mark.parametrize(
    ("failure", "why"),
    [
        (_api_exception(403), METRICS_403),
        (_api_exception(404), METRICS_404),
        (_api_exception(503), METRICS_503),
        (TimeoutError("read timed out"), "the metrics API hung and the deadline fired"),
        (ConnectionError("connection refused"), "metrics-server is not listening"),
        (RuntimeError("boom"), "an unexpected client-side failure"),
    ],
)
def test_every_metrics_failure_yields_absent_on_both_tiers(failure: Exception, why: str) -> None:
    # R7's seam half: NO metrics failure reaches the caller as an exception. The 403 is the day-one
    # state (the grant is pushed but not deployed), so it is proved alongside the rest rather than
    # left to a live cluster to discover.
    client = _metrics_client(FakeMetricsV1(node_error=failure, pod_error=failure))

    assert client.read_node_memory_usage("srvk8s4") is None, why
    assert client.list_pod_memory_usage() is None, why


@pytest.mark.parametrize(
    "payload",
    [
        {"usage": {}},  # no memory key
        {"usage": {"memory": "not-a-quantity"}},  # unparseable quantity
        {},  # no usage at all
    ],
)
def test_a_malformed_node_payload_yields_absent(payload: dict[str, Any]) -> None:
    # A payload the controller cannot read is as unavailable as one that never arrived: absent, not
    # a KeyError/ValueError escaping into GET /capacity.
    class Metrics:
        def get_cluster_custom_object(self, *_args: Any, **_kw: Any) -> Any:
            return payload

    assert K8sClient("ns", FakeCoreV1(), Metrics()).read_node_memory_usage("n") is None


def test_a_malformed_pod_payload_yields_absent_as_a_whole() -> None:
    # One unreadable item does not yield a half-populated mapping a caller would read as "these pods
    # are the only ones using memory" — the read is absent as a whole.
    class Metrics:
        def list_namespaced_custom_object(self, *_args: Any, **_kw: Any) -> Any:
            return {
                "items": [
                    {"metadata": {"name": "ok"}, "containers": [{"usage": {"memory": "1Gi"}}]},
                    {"metadata": {"name": "broken"}},  # no containers
                ]
            }

    assert K8sClient("ns", FakeCoreV1(), Metrics()).list_pod_memory_usage() is None


def test_the_metrics_reads_name_the_aggregated_api_and_carry_the_deadline() -> None:
    # Bounded (G-036): both reads go through the single _timeout() seam, so a dead metrics API
    # cannot hang an interactive request. Also pins the group/version/plural and the scope of each
    # read — NodeMetrics is cluster-scoped, PodMetrics is read in the controller's own namespace.
    metrics = FakeMetricsV1()
    client = K8sClient("kubecoder-prd", FakeCoreV1(), metrics)

    client.read_node_memory_usage("srvk8s4")
    client.list_pod_memory_usage()

    node_call, pod_call = metrics.calls
    assert node_call[0] == "get_cluster_custom_object"
    assert node_call[1] == ("metrics.k8s.io", "v1beta1", "nodes", "srvk8s4")
    assert node_call[2]["_request_timeout"] == IMPERATIVE_REQUEST_TIMEOUT_SECONDS
    assert pod_call[0] == "list_namespaced_custom_object"
    assert pod_call[1] == ("metrics.k8s.io", "v1beta1", "kubecoder-prd", "pods")
    assert pod_call[2]["_request_timeout"] == IMPERATIVE_REQUEST_TIMEOUT_SECONDS


def test_an_unavailable_metrics_api_logs_one_quiet_line_per_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An unavailable metrics API is the EXPECTED day-one state, so it must not read like an
    # incident: one WARNING line per read naming the HTTP status that distinguishes the causes, no
    # ERROR and no traceback (a `logger.exception` here would print a stack per capacity request).
    client = _metrics_client(
        FakeMetricsV1(node_error=_api_exception(403), pod_error=_api_exception(403))
    )

    with caplog.at_level(logging.DEBUG, logger=K8S_LOGGER):
        client.read_node_memory_usage("srvk8s4")
        client.list_pod_memory_usage()

    assert [record.levelname for record in caplog.records] == ["WARNING", "WARNING"]
    assert [record.exc_info for record in caplog.records] == [None, None]
    node_line, pod_line = (record.getMessage() for record in caplog.records)
    assert "NodeMetrics" in node_line and "HTTP 403" in node_line
    assert "PodMetrics" in pod_line and "HTTP 403" in pod_line


def test_a_non_api_failure_names_its_type_in_the_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A read timeout carries no HTTP status, so the line falls back to the exception's type and
    # message — otherwise "unavailable ()" would tell an operator nothing about which way it failed.
    client = _metrics_client(FakeMetricsV1(node_error=TimeoutError("read timed out")))

    with caplog.at_level(logging.DEBUG, logger=K8S_LOGGER):
        client.read_node_memory_usage("srvk8s4")

    assert "TimeoutError: read timed out" in caplog.records[0].getMessage()


def test_a_successful_metrics_read_stays_silent(caplog: pytest.LogCaptureFixture) -> None:
    # The module's rule holds in the other direction: a read that answered decided nothing and says
    # nothing, so the capacity view does not write two lines per request into the log.
    client = _metrics_client(FakeMetricsV1(pod_usage={"proj-abc123": ["512Mi"]}))

    with caplog.at_level(logging.DEBUG, logger=K8S_LOGGER):
        client.read_node_memory_usage("srvk8s4")
        client.list_pod_memory_usage()

    assert caplog.records == []


# --- slice 201: the API server's certificate is verified unless the deployment opts out ---


@pytest.mark.parametrize("value", ["false", "FALSE", " no ", "0", "off"])
def test_only_an_explicit_false_disables_api_certificate_verification(value: str) -> None:
    # The opt-out is what a cluster whose API-server CA this build rejects sets, spelled any of the
    # ways a chart value renders a boolean.
    assert verify_api_certificate({K8S_VERIFY_SSL_ENV: value}) is False


@pytest.mark.parametrize("environ", [{}, {K8S_VERIFY_SSL_ENV: ""}, {K8S_VERIFY_SSL_ENV: "true"}])
def test_the_api_certificate_is_verified_by_default(environ: dict[str, str]) -> None:
    # Unset is the deployment that said nothing and a blank is the chart value that rendered
    # empty; neither is an opt-out, so both verify. Anything unrecognised does too — weakening the
    # connection takes a deliberate false.
    assert verify_api_certificate(environ) is True
    assert verify_api_certificate({K8S_VERIFY_SSL_ENV: "maybe"}) is True
