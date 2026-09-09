"""Uncommanded pod departure (slice 082, CT-11..CT-24).

The env's pod was evicted / drained / deleted and **KubeCoder did not ask for it**. The detector
must reach ``error`` within *seconds* (no 300 s grace, no flicker through ``starting``), say
something honest about what happened, and — this is where the bugs live — stay **completely quiet**
on every removal the controller itself commanded.

Everything here drives the **composed change hook** (``make_context``'s ``on_change``, wired exactly
as ``context.py`` wires it: observe → check → reconcile), entered the way production enters it: a
pod event, a **service** event, and a **resync replay**. Nothing calls the detector directly.

Two rules this file is written to obey, both from ``INVARIANT.md``:

- **Seed both worlds.** ``seed_pod`` puts the pod where the watch *and* an imperative ``get_pod``
  can see it. A suppression test that seeds only the cache would pass because the fake apiserver
  404s — i.e. for the wrong reason, and it would keep passing with the marker gate deleted. So the
  marker's state is asserted **explicitly** in every suppression test.
- **Never prove a suppression by holding the job slot.** The slot is taken on the *worker* thread,
  so a merely queued bring-up holds nothing — for an unbounded time. The restart tests use
  :class:`DeferredExecutor` and assert ``job_in_flight`` is ``None`` at the moment the events are
  fed, so what they prove is the marker, not the slot.

All fake-only: no cluster, no network, no clock advance, no stuck-env pass.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kubecoder_contracts import Environment, EnvIssue, EnvStatus, IssueSeverity
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import LABEL_ENV_ID, LABEL_MANAGED_BY, MANAGED_BY
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.departure import departure_error, failed_pod_error
from kubecoder_controller.env_gate import JobKind, SafePoint
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LivePod, PodLiveness, live_pod_from_obj
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.pod_alive import pod_now

from .conftest import (
    SLOW,
    CountingCoreV1,
    DeferredExecutor,
    FakeCoreV1,
    MovingStore,
    RecordingFleetHub,
    SlowReadStore,
    _api_exception,
    make_context,
    now,
    race,
    seed_pod,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
ENV = "pvginkel-da-abc123"
# The bring-up reads this off the share (write_env plants it in the primary checkout). Port-less —
# no Service — which keeps the re-drive tests to the pod path they are actually about.
MANIFEST = {"cwd": "DesignAssistant"}


class BlockingReadCore(FakeCoreV1):
    """A fake apiserver that **serves** the confirming read and then holds the *answer* in flight —
    and only for the thread named ``watch``, so the other thread's reads (the Retry's bring-up, the
    marker's own stamp) run normally while the detector's is stuck.

    Serving first is the whole point, and getting it backwards makes the test vacuous: the window
    this models is *"the verdict was true when it was taken, and became stale in transit"*. A fake
    that blocked **before** reading would simply return the post-Retry world and the detector would
    see a live pod — proving nothing. The ``finally`` is what pins the verdict (a 404 → ``absent``)
    at call time and delivers it late."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.in_read = threading.Event()
        self.release = threading.Event()

    def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        try:
            return super().read_namespaced_pod(name, _ns, **_kw)
        finally:
            if threading.current_thread().name == "watch":
                self.in_read.set()
                self.release.wait(5)


def _hook(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    **kwargs: Any,
) -> tuple[ControllerContext, Any]:
    """The wired composition root: (context, on_change) — the hook the watch calls, with the
    departure check composed ahead of the reconciler exactly as production wires it."""
    context = make_context(config, settings, metadata_store, **kwargs)
    return context, context.watch._on_change


def _pod(env_id: str = ENV, **kwargs: Any) -> dict[str, Any]:
    return {
        "metadata": {
            "name": naming.pod_name(env_id),
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
        },
        **kwargs,
    }


def _service_obj(env_id: str = ENV) -> dict[str, Any]:
    return {
        "metadata": {
            "name": naming.service_name(env_id),
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
        },
        "status": {"load_balancer": {"ingress": [{"ip": "10.2.1.9"}]}},
    }


def _live(core: FakeCoreV1, context: ControllerContext, **kwargs: Any) -> dict[str, Any]:
    """A pod that is alive in BOTH worlds — the cluster (what the confirming read asks) and the
    cache (what triggers the hook)."""
    obj = seed_pod(core, ENV, **kwargs)
    context.cache.set_pod(ENV, live_pod_from_obj(obj))
    return obj


def _running(
    core: FakeCoreV1,
    context: ControllerContext,
    on_change: Any,
    store: MetadataStore,
    *,
    op: EnvOp = EnvOp.create,
) -> None:
    """An env that is up and **marked**: the pod is alive in both worlds and one hook entry has
    stamped the pod-alive marker — the precondition every departure branch is gated on."""
    write_env(store, ENV, REPO, op=op, manifest=MANIFEST)
    _live(core, context)
    on_change(ENV)
    assert store.read(ENV).pod_alive_at is not None, "the fixture must leave the env MARKED"
    assert context.store.get(ENV).status is EnvStatus.running


def _corpse(
    core: FakeCoreV1,
    context: ControllerContext,
    *,
    reason: str | None = "Evicted",
    died_with: str | None = None,
    restarted_with: str | None = None,
) -> dict[str, Any]:
    """The node-pressure eviction that leaves the pod OBJECT behind: phase ``Failed`` with the
    pod-level ``reason: Evicted``, in BOTH worlds — the cluster (what the confirming read asks) and
    the cache (what triggers the hook).

    Two things it deliberately does not fake. The cached snapshot is built by ``live_pod_from_obj``
    — the watch's own extraction — so the reason the recorder sees is *lifted* exactly as production
    lifts it (live.py) rather than hand-stubbed. And the corpse is seeded into the write-path store
    too, so it OWNS the pod name: a Retry's ``create_pod`` then hits the plain AlreadyExists 409 and
    takes the replace path, as it does on the cluster.

    The two container kwargs are the two **different** things a container status can say, and the
    difference decides which message the corpse gets — so they are modelled the way kubelet writes
    them, not the way one might wish:

    - ``died_with`` — the terminal state of the instance that just died: ``state.terminated``, with
      ``restart_count: 0``. This is what a container the node killed leaves. ``live._death_reason``
      (slice 110) **reads** it, so it lands on ``LivePod.death_reason`` — the death cause the
      failed-pod message now names. ``live._restart_reason`` still never reads ``state.terminated``,
      so ``restart_reason`` stays ``None`` for it.
    - ``restarted_with`` — a *previous* instance's termination: ``last_state.terminated`` with a
      non-zero ``restart_count``, i.e. a restart the pod **survived** before it later died. This is
      the only container token ``live._restart_reason`` lifts onto ``restart_reason``; on its own
      (no ``died_with``, no pod-level ``reason``) the corpse carries **no** death token, so
      ``death_reason`` stays ``None``. A pod-level ``reason`` (other than ``Evicted``) also lands on
      ``death_reason`` (``live._death_reason`` reads it, pod-level winning)."""
    obj = seed_pod(core, ENV, phase="Failed", ready=False, reason=reason)
    if died_with is not None or restarted_with is not None:
        status: dict[str, Any] = {"restart_count": 2 if restarted_with else 0}
        if died_with is not None:
            status["state"] = {"terminated": {"reason": died_with, "exit_code": 137}}
        if restarted_with is not None:
            status["last_state"] = {"terminated": {"reason": restarted_with, "exit_code": 137}}
        obj["status"]["container_statuses"] = [status]
    core.pods_named[naming.pod_name(ENV)] = obj
    context.cache.set_pod(ENV, live_pod_from_obj(obj))
    return obj


def _evict(core: FakeCoreV1, context: ControllerContext) -> None:
    """The pod is gone from the cluster and from the cache — an eviction whose events the watch
    already processed (``DELETED`` pops the cache slot)."""
    core.delete_namespaced_pod(naming.pod_name(ENV), "kubecoder-prd")
    context.cache.set_pod(ENV, None)


def _verdict(env: Environment) -> tuple[EnvStatus, str | None, list[EnvIssue]]:
    """Everything the departure recorder can put on a projection. A frame whose verdict is
    unchanged is a frame this recorder had no part in."""
    return (env.status, env.status_reason, env.issues)


def _errored(fleet: RecordingFleetHub) -> bool:
    """Did the env's published projection reach ``error``? The recorder pages nobody now — it
    records, and the client derives the page from the arrival it watches on the stream."""
    return EnvStatus.error in fleet.transitions(ENV)


# --- CT-11: the invariant as a property — no marker, no branch, ever --------------------


@pytest.mark.parametrize("cache_shape", ["terminating", "absent"])
@pytest.mark.parametrize("entry", ["pod-event", "service-event", "resync-replay"])
def test_no_marker_no_branch_for_any_cache_shape_from_any_entry_point(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    cache_shape: str,
    entry: str,
) -> None:
    # CT-11: THE invariant, as a property. The marker is the whole gate: with no marker, nothing
    # the detector can be shown — a dying pod, no pod at all — is evidence that anything departed,
    # because nothing ever observed this env's pod alive under this op. Holds from every entry
    # point the composed hook has.
    core = CountingCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, _on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)  # unmarked: no pod ever seen alive
    core.services = [_service_obj()]  # so the env survives a relist (it is replayed)
    if cache_shape == "terminating":
        pod = seed_pod(core, ENV, deleting=True, ready=False)
        context.cache.set_pod(ENV, LivePod(phase="Running", ready=False, deleting=True))
        pod_event = {"type": "MODIFIED", "object": pod}
    else:
        # The pod is gone from the cluster entirely, so the event that carries it is the DELETED
        # (which pops the cache slot) — not a MODIFIED, which would put it back.
        context.cache.set_pod(ENV, None)
        pod_event = {"type": "DELETED", "object": _pod()}

    if entry == "pod-event":
        context.watch.on_event("pods", pod_event)
    elif entry == "service-event":
        context.watch.on_event("services", {"type": "MODIFIED", "object": _service_obj()})
    else:
        context.watch._resync_and_replay("pods")

    meta = metadata_store.read(ENV)
    assert meta.pod_alive_at is None  # the gate this test is ABOUT — assert it, don't assume it
    assert meta.issues == []
    assert not _errored(fleet)
    assert core.pod_reads == 0  # and an unmarked env never even reaches the apiserver (CT-16)


# --- CT-12/CT-13: the terminating branch — fast, and with no flicker --------------------


def test_a_terminating_pod_records_the_error_on_that_very_event(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-12: the strong signal — the departure is caught while the pod is still THERE to prove it
    # existed. No clock is advanced and no stuck-env pass runs anywhere in this test: the env is in
    # `error` on the terminating MODIFIED itself, seconds after the eviction, not 300 s later.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    op_set_at = metadata_store.read(ENV).op_set_at

    # the eviction: the pod is now Terminating in the cluster, and the watch delivers it
    terminating = seed_pod(core, ENV, deleting=True, ready=False)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})

    meta = metadata_store.read(ENV)
    assert meta.has_error
    assert context.store.get(ENV).status is EnvStatus.error
    # the grace window was never in play — the anchor it is measured from has not even moved
    assert meta.op_set_at == op_set_at


def test_the_real_eviction_sequence_produces_no_starting_flicker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-13: the whole bug, end to end. Today the env goes running → starting (a pod-less bring-up
    # op is a PENDING status) → 5 minutes of limbo → a false "the controller restarted" error.
    # Against the real event sequence — two terminating MODIFIEDs, then the DELETED — the env must
    # make exactly ONE transition, straight to error: the recorded error wins over the pod
    # (status.py), so even the still-present terminating pod cannot derive `starting`.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)

    terminating = seed_pod(core, ENV, deleting=True, ready=False)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    core.delete_namespaced_pod(naming.pod_name(ENV), "kubecoder-prd")
    context.watch.on_event("pods", {"type": "DELETED", "object": terminating})

    # ONE transition, and it is the right one.
    assert fleet.transitions(ENV) == [EnvStatus.running, EnvStatus.error]
    assert context.store.get(ENV).status is EnvStatus.error


# --- CT-14: the absent branch ----------------------------------------------------------


def test_an_absent_pod_records_the_error_on_the_next_hook_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-14: the pod is simply gone (a force-delete, or the terminating events were lost in a
    # stream gap). The cache is pod-less, the cluster has no such pod, and the marker says it WAS
    # alive under this op → the confirming read 404s → absent → error, with no clock advance.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _evict(core, context)
    on_change(ENV)

    assert metadata_store.read(ENV).has_error
    assert context.store.get(ENV).status is EnvStatus.error


# --- CT-15: the confirming read is what makes a lossy cache harmless --------------------


def test_a_stale_deleted_after_a_recreate_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Lossy shape 1: `set_pod(env_id, None)` POPS the slot, so on a DELETED the cache ALWAYS reads
    # pod-absent — including when the pod the DELETED refers to has already been replaced by a live
    # one. The cache alone would fire here. The read says the pod is alive: no error.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    context.cache.set_pod(ENV, None)  # the stale DELETED — but the cluster still has a live pod
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []
    assert context.store.get(ENV).status is not EnvStatus.error


def test_a_relist_that_wiped_the_cache_entry_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Lossy shape 2: `replace_pods` swaps the WHOLE map on any relist, and the two watch threads
    # relist independently — so a services-thread reconnect can momentarily wipe a live env's pod
    # entry. The read restores the truth.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    context.cache.replace_pods({})
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []


def test_a_stale_terminating_snapshot_after_the_bringup_completed_does_not_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Lossy shape 3: the watch thread handles events serially, so a terminating snapshot can be
    # processed long after the world moved on — the new pod is already up. The read answers as of
    # the point of DECISION, not as of the event.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    context.cache.set_pod(ENV, LivePod(phase="Running", ready=False, deleting=True))
    on_change(ENV)  # the stale terminating snapshot — the cluster's pod is alive

    assert metadata_store.read(ENV).issues == []


def test_the_confirming_read_classifies_a_pod_with_no_status_block(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The dual shape, half 1: a pod object with NO `status` key at all (a just-created pod the
    # apiserver has not filled in yet). `live_pod_from_obj` defaults it to phase "Unknown", not
    # deleting, not failed → ALIVE. A hand-rolled `obj["status"]["phase"]` walk would raise here
    # (and be swallowed as "no error recorded"), or worse, read it as departed.
    core = FakeCoreV1(pods=[_pod()])  # no "status" block
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    core.pods = [_pod()]  # …and the cluster's pod goes back to having no status block
    context.cache.set_pod(ENV, None)

    assert pod_now(context.k8s, ENV) is PodLiveness.alive
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []


def test_the_confirming_read_classifies_a_model_object_not_just_a_dict() -> None:
    # The dual shape, half 2: `get_pod` returns a plain DICT from FakeCoreV1 but a V1Pod MODEL
    # object in production. Both are normalised through the watch's own `live_pod_from_obj`
    # extraction, so the classification is proved here against the attribute-shaped object the
    # suite otherwise never sees — a dict-only walk would pass every other test and misbehave on
    # the cluster.
    class ModelCoreV1(FakeCoreV1):
        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            return SimpleNamespace(
                metadata=SimpleNamespace(name=name, deletion_timestamp="2026-07-01T12:00:00Z"),
                status=SimpleNamespace(phase="Running", conditions=[], container_statuses=[]),
                spec=SimpleNamespace(node_name="srvk8s4"),
            )

    k8s = K8sClient("kubecoder-prd", ModelCoreV1(), None)

    assert pod_now(k8s, ENV) is PodLiveness.terminating


# --- CT-30: the `failed` row — the corpse the eviction leaves behind --------------------


def test_an_evicted_corpse_records_the_eviction_error_not_the_departure_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-30, and the before/after of this task: until it landed, this test asserted the corpse
    # recorded NOTHING (the `failed` row was task 03's explicit non-outcome). The node-pressure
    # eviction — the operator's actual prd symptom — does not remove the pod: it leaves the OBJECT
    # behind in phase Failed. Such an env was already *loud* (the failed phase derives `error` on
    # its own, which emits the one loud Telegram event) and completely *mute*: nothing recorded WHY,
    # so the error card explained nothing.
    #
    # And it must be the EVICTION text, not the departure one. A corpse is *present*, so "the pod
    # was removed without KubeCoder stopping it" would be a plain lie about what the operator is
    # looking at — the two incidents stay distinguishable, which is the whole point of the split.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context)
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error("Evicted", None, error.time)  # …the eviction text
    assert error != departure_error(error.time)  # …and NOT the departure text
    detail = error.detail.lower()
    assert "evicted" in detail and "pressure" in detail  # it names what actually happened
    assert "start the environment" in detail  # and how to get it back
    assert context.store.get(ENV).status is EnvStatus.error
    # The card now EXPLAINS the error it was already showing (the recorded detail wins as the
    # status_reason — store.py), and the operator was paged exactly once.
    assert context.store.get(ENV).status_reason == error.detail
    assert fleet.transitions(ENV).count(EnvStatus.error) == 1


def test_a_corpse_records_once_pages_once_and_reads_the_apiserver_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-30, idempotence — and it is NOT a new guard: the recorded error IS the latch (gate 2), so
    # every later hook entry for the same corpse is a no-op *ahead of the read*. The corpse's own
    # MODIFIEDs, its Service's events and the ≤300 s resync replay all keep arriving while it lies
    # there; none of them may record a second error, page a second time, or cost a second read.
    #
    # Until this task landed, this test asserted the opposite half — that a corpse, having nothing
    # recorded, re-confirmed on EVERY hook entry forever. The latch is the efficiency property the
    # recorder delivers, so it is asserted rather than deleted.
    core = CountingCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)
    corpse = _corpse(core, context)

    context.watch.on_event("pods", {"type": "MODIFIED", "object": corpse})
    recorded = metadata_store.read(ENV).latest_error
    assert recorded is not None
    latched_reads = core.pod_reads

    for _ in range(5):
        on_change(ENV)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": corpse})
    context.watch.on_event("services", {"type": "MODIFIED", "object": _service_obj()})
    context.watch._resync_and_replay("pods")

    # The list, not just its newest entry: the store APPENDS, so `latest_error == recorded` alone
    # would pass on a second identical write. One incident leaves exactly ONE entry.
    assert metadata_store.read(ENV).issues == [recorded]
    assert fleet.transitions(ENV).count(EnvStatus.error) == 1  # ONE page for the incident
    assert core.pod_reads == latched_reads  # …and not one further confirming read


def test_a_failed_pod_with_no_reason_still_gets_an_honest_message(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-30: the corpse whose reason the controller does not hold. The message must still be honest
    # and non-empty — never a blank card, never the pending rider ("Starting pod", which a failed
    # pod must never get), and never a claim of an eviction that was not reported.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason=None)  # dead, with no cause the controller can name
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error(None, None, error.time)
    detail = error.detail
    assert detail.strip()  # never blank
    assert "evict" not in detail.lower()  # never guess an eviction (which would carry `Evicted`)…
    assert "will not restart it" in detail  # …but do say the pod is dead for good
    assert "Start it" in detail
    assert "did not say" not in detail  # …and never blame the cluster for a silence (CT-30g)
    assert context.store.get(ENV).status_reason == detail
    assert context.store.get(ENV).status_reason != "Starting pod"


def test_the_two_token_corpse_names_the_terminal_cause_it_now_carries(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-01, the headline behaviour change: a corpse carrying BOTH tokens. The pod goes `Failed`
    # with a pod-level reason, and the container that just died carries its own terminal reason in
    # `state.terminated`, with `restart_count: 0` — never restarted, so no `last_state`. The lift
    # is token-agnostic, so the pair below is illustrative rather than a shape to expect.
    #
    # `live._death_reason` (slice 110) reads the pod-level token (beyond `Evicted`) and the
    # just-died container's `state.terminated`, so this corpse now reaches the recorder with a
    # death cause on `death_reason` — where before both tokens were dropped and it said "no cause
    # to name". The message now NAMES that a terminal reason was reported. `restart_reason` stays
    # `None`: the survived-restart lift reads neither field, so the two questions stay separate.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason="Shutdown", died_with="ContainerStatusUnknown")
    pod = context.cache.get_pod(ENV)
    assert pod.restart_reason is None  # the restart lift still drops both tokens…
    assert pod.death_reason == "Shutdown"  # …and the death lift names the pod-level cause
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error(None, "Shutdown", error.time)
    detail = error.detail
    assert "no cause to name" not in detail  # it is NO longer holding nothing — it names one
    assert "reported a terminal reason" in detail  # what IS true now: a cause was reported
    assert "did not say" not in detail  # still never allege a silence
    assert "ContainerStatusUnknown" not in detail and "Shutdown" not in detail  # no raw token
    assert "evict" not in detail.lower()  # and no guess at an eviction this pod cannot have had
    assert "will not restart it" in detail
    assert "Start it" in detail
    assert context.store.get(ENV).status is EnvStatus.error
    assert context.store.get(ENV).status_reason == detail


def test_a_survived_restart_token_alone_gets_the_no_cause_card_not_dressed_as_a_death(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-30d / CT-12: a corpse that survived an involuntary restart (here an OOM kill:
    # `last_state.terminated` with `restart_count: 2`) and then died carrying NO death token — no
    # pod-level reason, no `state.terminated`. `live._restart_reason` lifts the OOM token onto
    # `restart_reason`, but `live._death_reason` finds nothing, so `death_reason is None`.
    #
    # The death message is keyed on `death_reason`, not `restart_reason`, so this corpse gets the
    # plain no-cause card — byte-for-byte the reason-`None` text. The survived-restart token is NOT
    # dressed up as the death cause: it rides its own `PodInfo.restart_reason` field (store.py),
    # and the card never claims the cluster was silent.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason=None, restarted_with="OOMKilled")
    pod = context.cache.get_pod(ENV)
    assert pod.restart_reason == "OOMKilled"  # the survived-restart lift, as prd lifts it…
    assert pod.death_reason is None  # …and no death token: the death lift reads neither field
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error("OOMKilled", None, error.time)
    detail = error.detail
    assert "did not say" not in detail  # never allege a silence this module never looked for
    assert "OOMKilled" not in detail  # the curation contract holds: no raw token on the card
    assert "no cause to name" in detail  # the honest claim: the controller holds no death cause
    assert "evict" not in detail.lower()  # no guess at an eviction (it would carry `Evicted`)
    assert "will not restart it" in detail  # still says the pod is dead for good…
    assert "Start it" in detail  # …and how to get it back
    assert context.store.get(ENV).status is EnvStatus.error
    assert context.store.get(ENV).status_reason == detail


@pytest.mark.parametrize("token", ["NodeAffinity", "UnexpectedAdmissionError", "Shutdown"])
def test_a_pod_level_only_token_names_the_cause_without_dumping_it(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    token: str,
) -> None:
    # CT-01 + CT-30g: the corpse whose reason is pod-level ONLY — a kubelet admission reject
    # (`NodeAffinity`, `UnexpectedAdmissionError`), or any other pod-level token arriving with no
    # container status at all. `live._restart_reason` lifts a pod-level token only when it is
    # `Evicted`, so `restart_reason` stays `None`; but `live._death_reason` (slice 110) reads any
    # pod-level token beyond `Evicted`, pod-level winning, so all of these now land on
    # `death_reason`.
    #
    # So the card NAMES that a terminal reason was reported — the opposite of the old "no cause to
    # name" — while still holding the curation contract (no raw token) and never alleging the
    # cluster was silent (that would be the claim 06a retired).
    #
    # (Reachability: an admission reject is created `Pending`, which the marker counts as alive — so
    # the corpse that follows IS under the marker and the failed branch does fire on it.)
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason=token)  # pod-level only: no container status at all
    pod = context.cache.get_pod(ENV)
    assert pod.restart_reason is None  # the restart lift takes no pod-level token but `Evicted`…
    assert pod.death_reason == token  # …and the death lift takes it, pod-level winning
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error(None, token, error.time)
    detail = error.detail
    assert "did not say" not in detail  # never allege a silence this module never looked for
    assert token not in detail  # the curation contract holds: no raw token in the prose
    assert "reported a terminal reason" in detail  # what IS true: a cause was reported
    assert "no cause to name" not in detail  # …and it no longer claims to hold nothing
    assert "evict" not in detail.lower()  # …and no guess at an eviction (it would carry `Evicted`)
    assert "will not restart it" in detail
    assert "Start it" in detail
    assert context.store.get(ENV).status_reason == detail


def test_no_failed_pod_message_ever_claims_the_cluster_was_silent() -> None:
    # CT-30e / CT-01: the three branches stay three and stay distinct — the eviction sentence
    # (keyed on `restart_reason == "Evicted"`), the named-terminal-cause sentence (keyed on a
    # `death_reason`), and the no-cause sentence (`death_reason is None`) — and none of them makes
    # the two claims the recorder cannot substantiate:
    #
    #   - "the cluster did not say": the module reads only what `live._death_reason` lifts, so a
    #     `None` death token means it read no terminal reason, never that the cluster reported none;
    #   - "maybe an eviction": an eviction ALWAYS carries pod-level `Evicted`, lifted onto
    #     `restart_reason`, so it always takes the first branch — the other two have thereby
    #     established this death was NOT one, and neither guesses it.
    stamp = now()
    evicted = failed_pod_error("Evicted", None, stamp)
    named = failed_pod_error(None, "Shutdown", stamp)  # a death token the corpse now carries
    none_held = failed_pod_error(None, None, stamp)

    assert "pressure" in evicted.detail  # the eviction sentence, signed off and unchanged
    assert "reported a terminal reason" in named.detail  # names that a cause was reported…
    assert "no cause to name" not in named.detail  # …and no longer claims to hold nothing
    assert "no cause to name" in none_held.detail  # nothing in hand at all — the honest claim
    for error in (named, none_held):
        assert "did not say" not in error.detail  # never a claim of silence
        assert "evict" not in error.detail.lower()  # …and never the eviction guess
        assert "Shutdown" not in error.detail  # …and never a raw token on the card
        assert error.detail.strip()
    assert len({evicted.detail, named.detail, none_held.detail}) == 3


def test_the_eviction_message_never_overwrites_an_error_already_recorded(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-30f: the no-error gate (`_suspect`) is a GATE, never an overwrite — and it is load-bearing
    # twice over (INVARIANT.md, "The pod deletes"). Besides idempotence, it is what makes the
    # create_pod give-up safe: 05a's `PodNameStillTaken` leaves the [delete → recreate] window
    # marked and pod-less, and `_bring_up` records its error while it still HOLDS the job slot,
    # handing off to this gate the instant the slot's gate lets go. Letting the more specific
    # eviction text overwrite that recorded error — tempting, since it reads better — silently
    # re-opens the window. It must not, and nothing tested it.
    core = CountingCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    # The give-up: create_pod found a corpse, deleted it, the name was still taken at the cap, and
    # the bring-up recorded THAT — the operator-facing sentence 05a wrote (k8s.py).
    recorded = EnvIssue(
        severity=IssueSeverity.error,
        title="the environment's pod could not be created",
        detail=(
            f"pod {naming.pod_name(ENV)} was dead (failed) and the controller deleted it, but it "
            "was still present 30s after the delete; the replacement pod was never created"
        ),
        time=now(),
    )
    metadata_store.append_issue(ENV, recorded)
    corpse = _corpse(core, context)  # …and the corpse is (still) lying there, Failed + Evicted
    latched_reads = core.pod_reads

    on_change(ENV)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": corpse})
    context.watch._resync_and_replay("pods")

    kept = metadata_store.read(ENV).latest_error
    assert kept == recorded  # the env's ORIGINAL error, not the more specific eviction one
    assert metadata_store.read(ENV).issues == [recorded]  # and nothing appended beneath it
    assert kept != failed_pod_error("Evicted", None, kept.time)
    assert context.store.get(ENV).status_reason == recorded.detail
    # …and the latch declines AHEAD of the read (gate 2 precedes gate 4): the corpse costs nothing
    assert core.pod_reads == latched_reads


# --- CT-31: the quiet Retry — the case that actually happens -----------------------------


def test_the_retry_against_an_already_dead_corpse_is_completely_silent(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-31, THE case: the operator's Retry of an env whose pod was already dead when /start ran.
    # The recorder must stay quiet for the WHOLE Retry — including its slow half, where the
    # create_service replace enters this very hook with the corpse still lying there (create_pod has
    # not replaced it yet), and including any resync-replay in between. Otherwise the operator's own
    # fix pages them for the incident they are already fixing.
    #
    # The mechanism is the MARKER, and this test is written so that only the marker can pass it: the
    # bring-up is merely QUEUED (DeferredExecutor), so `job_in_flight` is None and the job slot
    # suppresses exactly nothing. `set_op(start)` cleared the marker, and a failed pod is never
    # evidence (pod_alive.py), so the corpse cannot re-stamp it.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        executor=executor,
    )
    _running(core, context, on_change, metadata_store)
    _corpse(core, context)
    on_change(ENV)  # the eviction itself: recorded, and the operator paged — once
    assert fleet.transitions(ENV).count(EnvStatus.error) == 1

    context.env_service.start(ENV)  # the Retry, queued behind the deferred executor

    assert context.env_service.job_in_flight(ENV) is None, "no slot is held — and none is needed"
    assert metadata_store.read(ENV).pod_alive_at is None  # THE gate: set_op(start) cleared it
    assert metadata_store.read(ENV).issues == []  # /start cleared the error too
    # /start re-renders the card itself: clearing the stored issues takes the eviction
    # explanation off the card while the corpse — still there, still Failed — keeps the status at
    # `error`, so the reconciler publishes the cleared projection and the client re-renders under
    # the status it is already holding — no arrival, so no lifecycle word. That is the operator's
    # own action redrawing their own card (the explanation is already gone, and the bot EDITS a
    # tracked card, which never notifies) — not this recorder firing. Anything MORE would be.
    assert fleet.published[-1].status_reason is None
    assert fleet.transitions(ENV) == [EnvStatus.running, EnvStatus.error]  # no second arrival
    published = len(fleet.published)
    # Everything this recorder owns, as of the frame the operator's own /start produced. The
    # corpse's live "pod failed" issue is derived from the pod, not written by the recorder, and it
    # is already standing here.
    quiet = _verdict(fleet.published[-1])

    # The Retry's slow half, with the corpse STILL present: the create_service replace fires a
    # service MODIFIED into this hook, and the ≤300 s replay walks the env for good measure.
    context.watch.on_event("services", {"type": "MODIFIED", "object": _service_obj()})
    context.watch._resync_and_replay("pods")
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []  # not one word about the corpse
    assert metadata_store.read(ENV).pod_alive_at is None  # the corpse never re-stamped the marker
    # The slow half does publish — the create_service replace assigns the load-balancer IP, a fact
    # that moved. What those frames carry from THIS recorder is nothing: same status, same reason,
    # same issues, and no second arrival at `error` for a client to page on.
    assert all(_verdict(e) == quiet for e in fleet.published[published:])
    assert fleet.transitions(ENV) == [EnvStatus.running, EnvStatus.error]

    # …and now let the queued bring-up run: create_pod replaces the corpse (slice 082's fifth pod
    # delete) and the env converges out of `error`.
    executor.run_pending()
    context.watch.on_event(
        "pods", {"type": "MODIFIED", "object": core.pods_named[naming.pod_name(ENV)]}
    )

    assert ("pod", naming.pod_name(ENV)) in core.deleted  # the corpse was replaced, not left
    assert metadata_store.read(ENV).issues == []
    assert metadata_store.read(ENV).pod_alive_at is not None  # the NEW pod stamped the marker
    assert context.store.get(ENV).status is not EnvStatus.error


def test_an_eviction_during_the_retry_of_a_live_pod_fires_and_then_self_heals(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-31, the KNOWN EXCEPTION (INVARIANT.md, "The case this does not cover") — documented, not
    # forbidden. An env can sit in `error` with its pod still ALIVE: _bring_up's try covers
    # everything after create_pod, so a failure there records an error while the pod is up. A /start
    # on such an env proceeds; set_op(start) clears the marker and the still-alive pod immediately
    # RE-STAMPS it — correctly, because it is alive. If that pod is then evicted mid-bring-up, this
    # recorder DOES fire during the operator's own Retry.
    #
    # That is honest — a real eviction happened — and the completing bring-up clears it, so the env
    # converges `running`. The forbidden "fix" is to let a failed pod stamp the marker: that would
    # re-open the quiet-Retry re-fire above, which is strictly worse.
    core = FakeCoreV1()
    executor = DeferredExecutor()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, executor=executor)
    _running(core, context, on_change, metadata_store)
    # the bring-up failed AFTER its pod was up (reconcile_front_services, the event reconcile)
    metadata_store.append_issue(
        ENV,
        EnvIssue(
            severity=IssueSeverity.error,
            title="environment bring-up failed",
            time=now(),
        ),
    )
    assert context.store.get(ENV).status is EnvStatus.error

    context.env_service.start(ENV)  # the Retry, queued
    on_change(ENV)  # …and the still-live pod re-stamps the marker under the new op

    assert metadata_store.read(ENV).pod_alive_at is not None

    _corpse(core, context)  # the pod is evicted while the bring-up is still queued
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    # it fires — and it is not wrong to (the eviction really happened)
    assert error == failed_pod_error("Evicted", None, error.time)

    executor.run_pending()  # the bring-up runs: it replaces the corpse and clears the error
    context.watch.on_event("pods", {"type": "MODIFIED", "object": _live(core, context)})

    assert metadata_store.read(ENV).issues == []  # the attempt cleared the list as it started
    assert context.store.get(ENV).status is EnvStatus.running  # the env converges, not sticks


# --- CT-32: one incident, one message — precedence over the departure branch -------------


def test_the_reap_of_a_recorded_corpse_records_no_second_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32: k8s garbage-collects the corpse eventually (or the operator clears it by hand), and the
    # pod object finally disappears — which is exactly what the DEPARTURE branch fires on. It must
    # not fire: the incident already has a message, and "the pod was removed without KubeCoder
    # stopping it" would overwrite the eviction that explains it with something both vaguer and
    # false. The no-recorded-error gate is what declines it — the same gate that makes the recorder
    # idempotent.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)
    corpse = _corpse(core, context)
    on_change(ENV)
    recorded = metadata_store.read(ENV).latest_error
    assert recorded == failed_pod_error("Evicted", None, recorded.time)

    _evict(core, context)  # the corpse is reaped: the pod object is gone from the cluster
    context.watch.on_event("pods", {"type": "DELETED", "object": corpse})
    on_change(ENV)

    assert metadata_store.read(ENV).issues == [recorded]  # intact — no departure text appended
    assert context.store.get(ENV).status_reason == recorded.detail
    assert fleet.transitions(ENV).count(EnvStatus.error) == 1  # and no second page


def test_a_stale_failed_snapshot_after_the_corpse_was_replaced_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32, the other half: the watch handles events serially, so a Failed snapshot can be handled
    # long after a Retry replaced the corpse with a healthy pod. The confirming read answers as of
    # the point of DECISION — it sees the live pod — so nothing is recorded. This is precisely why
    # the failed branch goes behind the same read as the departure branch, and never off the cache.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    # the cache carries the stale corpse; the cluster's pod (seeded by the fixture) is alive
    context.cache.set_pod(ENV, LivePod(phase="Failed", ready=False, restart_reason="Evicted"))
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []


# --- CT-33: the documented gap — a corpse that was never observed alive ------------------


def test_a_corpse_with_no_marker_records_nothing_and_is_still_loud_exactly_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-33, the gap the invariant costs, tested as such. A pod that reached a failed phase without
    # ever having been observed alive under the current op carries NO marker — a pod created and
    # evicted between two observations, or the one-off env whose corpse already existed when this
    # controller first started. Gate 2 declines, so no explanation is recorded.
    #
    # BOTH halves matter, and the second is what makes the gap acceptable rather than a regression:
    # the env still derives `error` from the phase and still emits exactly ONE loud
    # environment.error — no worse than before the slice, just unexplained. The forbidden "fix" is
    # to let a failed pod stamp the marker: that re-opens CT-31's quiet Retry.
    core = CountingCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start, manifest=MANIFEST)  # never seen alive
    _corpse(core, context)

    for _ in range(3):
        on_change(ENV)

    meta = metadata_store.read(ENV)
    assert meta.pod_alive_at is None  # the gate this test is ABOUT — assert it, don't assume it
    assert meta.issues == []  # …so the card carries no explanation: the gap, stated
    assert core.pod_reads == 0  # an unmarked env does not even reach the apiserver
    assert context.store.get(ENV).status is EnvStatus.error  # but the env IS loud…
    assert fleet.transitions(ENV).count(EnvStatus.error) == 1  # …exactly once, as it already was
    assert context.store.get(ENV).status_reason is None


# --- CT-16: read economy ---------------------------------------------------------------


def test_a_latched_error_issues_no_further_confirming_reads(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-16: the error is the latch. Once it is recorded, gate 2 stops every later event ahead of
    # the read — so a departed env costs exactly ONE confirming read, not one per event for as long
    # as it stays down. (The unmarked-env half of CT-16 is asserted in CT-11.)
    core = CountingCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    _evict(core, context)

    on_change(ENV)
    assert metadata_store.read(ENV).has_error
    reads_after_latch = core.pod_reads
    for _ in range(5):
        on_change(ENV)

    assert core.pod_reads == reads_after_latch


# --- CT-17: never latch on an unknown --------------------------------------------------


@pytest.mark.parametrize("boom", [_api_exception(500), TimeoutError("apiserver timed out")])
def test_a_failing_confirming_read_records_nothing_and_never_raises(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    boom: Exception,
) -> None:
    # CT-17: an apiserver blip / timeout on the read is an UNKNOWN, and the detector never latches a
    # loud, durable error on an unknown. It also must not raise into the watch thread — that would
    # kill the stream the whole controller runs on. The blip is *armed* after the fixture, so the
    # env is genuinely marked (the marker's own confirming read had to succeed first).
    class BoomCore(FakeCoreV1):
        armed = False

        def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
            if self.armed:
                raise boom
            return super().read_namespaced_pod(name, _ns, **_kw)

    core = BoomCore()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    context.cache.set_pod(ENV, None)
    core.armed = True

    on_change(ENV)  # must not raise

    assert metadata_store.read(ENV).issues == []


# --- CT-18: the error is HONEST --------------------------------------------------------


def test_the_recorded_error_says_what_actually_happened(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-18: the detail is what the operator reads — it becomes the env's status_reason and the body
    # of the bot's error card. The old text ("the controller restarted mid-bring-up") was simply
    # false for an evicted running env, which is half of what this slice exists to fix.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _evict(core, context)
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == departure_error(error.time)  # ONE definition of the text — task 04 reuses it
    detail = error.detail.lower()
    assert "without kubecoder stopping it" in detail  # it was not us
    assert "evicted" in detail and "deleted" in detail  # it was one of these — we cannot tell which
    assert "start it" in detail  # and this is how you get it back
    assert "restart" not in detail  # NEVER claim a controller restart that did not happen
    assert "never created" not in detail  # the pod existed — the marker is the proof
    assert context.store.get(ENV).status_reason == error.detail


# --- CT-19/CT-20: one page per departure; nothing re-driven; cleared by the Retry -------


def test_exactly_one_error_event_per_departure(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-19: the notification IS `environment.error` (the only loud Telegram event, D107). One
    # departure must page the operator ONCE, however many events the eviction produces.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)

    terminating = seed_pod(core, ENV, deleting=True, ready=False)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    _evict(core, context)
    context.watch.on_event("pods", {"type": "DELETED", "object": terminating})
    for _ in range(3):
        on_change(ENV)

    assert fleet.transitions(ENV).count(EnvStatus.error) == 1


def test_the_detector_creates_no_pod_and_a_start_clears_the_error_and_re_drives(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-20: the frozen policy is error-and-notify, NEVER auto-re-drive — the detection path must
    # not create a pod or submit a bring-up, ever. The operator's Retry is what re-drives, and it
    # converges `running`, not `error` (the successful bring-up clears the recorded error).
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _evict(core, context)
    for _ in range(3):
        on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error is not None
    assert core.pods_named == {}  # nothing was re-driven: no pod was created by the detector
    assert metadata_store.read(ENV).issues == [error]  # latched, not re-recorded ON TOP of itself

    context.env_service.start(ENV)  # the Retry the operator already has (InlineExecutor: it runs)

    assert metadata_store.read(ENV).issues == []  # the re-drive cleared it
    assert naming.pod_name(ENV) in core.pods_named  # and the bring-up created the pod
    assert metadata_store.read(ENV).pod_alive_at is None  # set_op(start) cleared the marker


# --- CT-21: every COMMANDED removal is structurally quiet -------------------------------


@pytest.mark.parametrize("command", ["stop", "kill", "delete"])
def test_a_commanded_removal_records_nothing_with_no_job_slot_held(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    command: str,
) -> None:
    # CT-21: stop / kill / delete all record their op BEFORE touching the pod, and `set_op` clears
    # the marker — so the env carries no evidence by the time its pod goes away. Structural, not a
    # special case. Driven on the DEFERRED executor so no job slot is held while the pod's events
    # are fed: what suppresses these is the marker, not the slot.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        executor=executor,
    )
    _running(core, context, on_change, metadata_store)

    getattr(context.env_service, command)(ENV)
    assert context.env_service.job_in_flight(ENV) is None  # nothing holds the slot — by design
    assert metadata_store.read(ENV).pod_alive_at is None  # the op write cleared the marker

    # the dying pod's events: it is still there, Terminating, then gone
    terminating = seed_pod(core, ENV, deleting=True, ready=False)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    _evict(core, context)
    context.watch.on_event("pods", {"type": "DELETED", "object": terminating})

    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)


def test_the_compensating_delete_after_a_supersede_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-21, the fourth removal: a bring-up superseded *after* create_pod deletes the pod it just
    # created (the I1 compensating delete). It is quiet for the same reason as the other three —
    # the superseding stop wrote its op first, so the marker was already gone.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, ENV, REPO, op=EnvOp.stop, manifest=MANIFEST)

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point is SafePoint.after_pod:
            context.env_service.stop(env_id)  # supersede + set_op(stop) + delete_pod

    context.env_service.gate.on_safe_point = hook
    context.env_service.start(ENV)  # inline: the bring-up runs, is superseded, and compensates

    assert ("pod", naming.pod_name(ENV)) in core.deleted  # the compensating delete fired
    assert context.env_service.job_in_flight(ENV) is None
    assert metadata_store.read(ENV).pod_alive_at is None

    context.cache.set_pod(ENV, None)
    on_change(ENV)

    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)


# --- CT-22: THE false positive — /stop → /start with the bring-up merely QUEUED ----------


def test_a_stop_start_restart_with_the_bringup_queued_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-22: the routine restart, and the false positive that would fire on EVERY one of
    # them. /start proceeds while the env is still `stopping`, so the old pod is still Terminating
    # when the new bring-up is submitted — and that bring-up is merely QUEUED: `job_in_flight` is
    # None (the slot is taken on the worker thread), so nothing but the marker suppresses this.
    # `set_op(start)` cleared the marker, and a terminating pod cannot re-stamp it (pod_alive.py).
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        executor=executor,
    )
    _running(core, context, on_change, metadata_store)

    context.env_service.stop(ENV)
    # the apiserver still serves the old pod, Terminating, for the whole grace period
    terminating = seed_pod(core, ENV, deleting=True, ready=False)
    context.env_service.start(ENV)  # queued behind the deferred executor

    assert context.env_service.job_in_flight(ENV) is None, "no slot is held — and none is needed"
    assert metadata_store.read(ENV).pod_alive_at is None  # THE gate: set_op(start) cleared it
    assert metadata_store.read(ENV).op is EnvOp.start

    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})
    context.watch.on_event("pods", {"type": "MODIFIED", "object": terminating})

    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)

    # …and now let the queued bring-up actually run: the new pod comes up and the env converges.
    _evict(core, context)  # the old pod finishes terminating
    executor.run_pending()
    context.watch.on_event("pods", {"type": "MODIFIED", "object": _live(core, context)})

    assert metadata_store.read(ENV).issues == []
    assert context.store.get(ENV).status is EnvStatus.running
    assert metadata_store.read(ENV).pod_alive_at is not None  # the NEW pod re-stamped the marker


# --- CT-23: a submitted-but-queued bring-up with no pod at all ---------------------------


def test_a_queued_create_with_no_pod_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-23: a fresh create, submitted and sitting in the queue behind four busy workers. There is
    # no pod, no slot held, and no marker — so there is nothing to have departed. This env is hit on
    # EVERY hook entry (it is in no cache), and it must stay silent on all of them.
    core = CountingCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        executor=executor,
    )
    env = context.env_service.create(REPO).env_id

    assert context.env_service.job_in_flight(env) is None
    assert metadata_store.read(env).pod_alive_at is None

    for _ in range(5):
        context.watch._on_change(env)

    assert metadata_store.read(env).issues == []
    assert not _errored(fleet)
    assert core.pod_reads == 0  # no marker → not one confirming read (CT-16)


def test_a_queued_start_on_a_stopped_env_records_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-23, the other half: a Start on a cleanly stopped env — pod-less, marker-less (the stop
    # cleared it) — with the bring-up queued.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        executor=executor,
    )
    write_env(metadata_store, ENV, REPO, op=EnvOp.stop, manifest=MANIFEST)

    context.env_service.start(ENV)

    assert context.env_service.job_in_flight(ENV) is None
    assert metadata_store.read(ENV).pod_alive_at is None
    for _ in range(3):
        on_change(ENV)

    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)


# --- CT-24: blast radius — the hook is not a pod-delete hook -----------------------------


def test_a_departure_is_detected_from_a_service_event(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-24: the hook fires for every pod AND service event. A force-delete (zero grace) produces no
    # further pod events at all, so the env's own Service churn — or its LB IP landing on the other
    # watch thread — is what carries the detection. Nothing here is a pod event.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _evict(core, context)
    context.watch.on_event("services", {"type": "MODIFIED", "object": _service_obj()})

    assert metadata_store.read(ENV).has_error
    assert context.store.get(ENV).status is EnvStatus.error


def test_a_departure_is_detected_from_a_resync_replay(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-24: and from the resync replay, which walks EVERY env-id the reconnect drives — the caches
    # ∪ the durably-known records — on each stream reconnect, the routine 300 s server timeout of
    # both streams. This is the backstop for a departure whose events were lost in the stream gap.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    core.services = [_service_obj()]

    core.delete_namespaced_pod(naming.pod_name(ENV), "kubecoder-prd")
    context.watch._resync_and_replay("pods")  # relist (the pod is gone) + replay every env-id

    assert metadata_store.read(ENV).has_error
    assert context.store.get(ENV).status is EnvStatus.error


@pytest.mark.parametrize("entry", ["service-event", "resync-replay"])
def test_a_healthy_env_stays_quiet_from_every_entry_point(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, entry: str
) -> None:
    # CT-24, the other side: the detector runs at moments when no pod event happened at all (an
    # env's main Service is created moments before its pod, and MetalLB's LB-IP lands later as a
    # MODIFIED on the other thread). A healthy env must be silent on all of them — and free: gate 1
    # stops on the cached live pod, with no read and no disk touched.
    core = CountingCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store)
    core.services = [_service_obj()]
    reads_after_stamp = core.pod_reads

    if entry == "service-event":
        context.watch.on_event("services", {"type": "MODIFIED", "object": _service_obj()})
    else:
        context.watch._resync_and_replay("services")

    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)
    assert context.store.get(ENV).status is EnvStatus.running
    assert core.pod_reads == reads_after_stamp  # the healthy env costs nothing, on every event


# --- the write half is atomic against the record it was decided from --------------------
# The decision spans a LOCK-FREE record read (gate 2) and a real apiserver round trip (gate 4), so
# the record can move under it — and the watch runs TWO threads that both enter the hook for the
# same env while the API thread mutates it. A verdict is therefore only written back after the
# record is re-read and re-validated INSIDE the store's per-env lock, against the very op instance
# the evidence was gathered under (the same discipline `pod_alive._stamp` uses; INVARIANT.md's
# atomicity precondition). Both tests below FAIL if that re-validation is removed.


@pytest.mark.parametrize("command", ["stop", "kill"])
def test_a_commanded_removal_racing_the_record_read_records_nothing(
    config: ControllerConfig, settings: Settings, tmp_path: Path, command: str
) -> None:
    # The race the sequential CT-21 cannot see. The detector reads the record (op=create, marker
    # present) and PAUSES there; the operator hits Stop; `set_op(stop)` clears the marker and the
    # pod is deleted. The detector resumes, its confirming read now says "absent" — and a detector
    # that trusted its stale snapshot would latch a loud "the pod went away, evicted or deleted"
    # error over a perfectly normal, successful Stop. The window is not hypothetical: the two watch
    # threads both enter the hook for the same env, and the API thread can Stop it at any instant.
    #
    # It cannot happen, and the reason is the ordering: every commanded removal records its op
    # BEFORE it touches the pod, so a read that finds the pod gone runs strictly after `set_op`
    # landed — and the in-lock re-read therefore sees it. The lock is what makes that ordering
    # observable to the writer.
    #
    # stop/kill only: they delete the pod on the API thread, which is what opens this window. A
    # DELETE deletes its pod from the *teardown* (a worker job submitted after `set_op(delete)` is
    # already durable), so a read that sees that pod gone is likewise strictly after the op write —
    # the same in-lock re-read declines it. Parametrizing it here would prove nothing: with the
    # teardown deferred the pod is still up, and with it inline the folder is gone. CT-21 covers it.
    store = SlowReadStore(tmp_path / "zfs")
    core = FakeCoreV1()
    fleet = RecordingFleetHub(store.root)
    context, on_change = _hook(
        config, settings, store, core_v1=core, fleet_hub=fleet, executor=DeferredExecutor()
    )
    _running(core, context, on_change, store)
    context.cache.set_pod(ENV, None)  # a lossy-cache blip — enough to let gate 1 through
    store.read_delay["slow-mutator"] = SLOW

    race(
        lambda: context.watch._on_change(ENV),  # the watch thread, paused inside its record read
        lambda: getattr(context.env_service, command)(ENV),  # the operator, mid-pause
    )

    final = store.read(ENV)
    assert final.op is EnvOp.stop  # both stop and kill converge the env to `stopped`
    assert final.pod_alive_at is None  # the commanded op cleared the marker…
    assert final.issues == []  # …so the departure verdict was declined, not written
    assert not _errored(fleet)


def test_a_retry_landing_during_the_confirming_read_records_nothing(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # The sharper half — and the one the marker check ALONE cannot catch. The detector's confirming
    # read is in flight (the pod really is gone) when the operator's Retry lands: `set_op(start)`
    # clears the marker, the bring-up recreates the pod, and the NEW pod is observed alive and
    # RE-STAMPS the marker. So by the time the detector takes the lock, the record satisfies every
    # gate again — bring-up op, no error, marker present — and a re-check of those *values* would
    # happily record a departure error on an env that is healthy and running RIGHT NOW.
    #
    # What declines it is that the evidence belongs to an op INSTANCE (op + opSetAt) that is no
    # longer the one the record is running: it is about the OLD pod, which really did depart, and
    # the operator has already dealt with it. Evidence gathered under one bring-up never lands under
    # the next.
    store = MetadataStore(tmp_path / "zfs")
    core = BlockingReadCore()
    fleet = RecordingFleetHub(store.root)
    context, on_change = _hook(config, settings, store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, store)
    observed_under = store.read(ENV).op_instance

    _evict(core, context)  # the pod is genuinely gone — the verdict WILL be "absent"
    watch = threading.Thread(target=lambda: context.departure.check(ENV), name="watch")
    watch.start()
    assert core.in_read.wait(5), "the confirming read never started"

    # …and while it is in flight, the operator Retries: a new op instance, a new pod, a new marker.
    context.env_service.start(ENV)  # inline: clears the error, set_op(start), recreates the pod
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))
    context.pod_alive.observe(ENV)  # the NEW pod is observed alive → the marker is stamped again
    assert store.read(ENV).pod_alive_at is not None  # every VALUE gate is satisfied once more…
    assert store.read(ENV).op_instance != observed_under  # …but it is a different op instance

    core.release.set()
    watch.join(timeout=5)
    assert not watch.is_alive()

    final = store.read(ENV)
    assert final.issues == []  # the stale verdict was declined
    assert context.store.get(ENV).status is EnvStatus.running  # the env is healthy, and stays so
    assert not _errored(fleet)


def test_a_bringup_already_holding_the_slot_declines_the_verdict(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # THE carve-out, pinned directly (INVARIANT.md §"The job slot is defence-in-depth — with exactly
    # one carve-out"): a window a bring-up opens *inside* `gate.job` is covered by the slot for its
    # whole length, and there the gate is not defence-in-depth — it is *the* suppressor. Here the
    # bring-up is parked at `before_pod` with the slot HELD and the pod genuinely absent, which is
    # what create_pod's [delete → recreate] (task 05) will make routine.
    #
    # This is the case the epoch alone cannot catch — the job acquired the slot BEFORE the baseline
    # was read, so its bump is already inside the baseline and nothing "moves" at the write. Only
    # `in_flight` declines it. The two gate-3 reads cover disjoint halves of the timeline, and this
    # is the half `in_flight` owns.
    store = MetadataStore(tmp_path / "zfs")
    core = FakeCoreV1()
    fleet = RecordingFleetHub(store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config, settings, store, core_v1=core, fleet_hub=fleet, executor=executor
    )
    _running(core, context, on_change, store)
    store.append_issue(
        ENV,
        EnvIssue(severity=IssueSeverity.error, title="bring-up failed", time=now()),
    )
    context.env_service.start(ENV)  # the Retry: set_op(start); the bring-up is QUEUED
    context.pod_alive.observe(ENV)  # the still-alive pod re-stamps the marker
    _evict(core, context)  # the pod is evicted; the bring-up is about to recreate it

    parked, release = threading.Event(), threading.Event()

    def park_before_pod(safe_point: SafePoint, _env_id: str) -> None:
        if safe_point is SafePoint.before_pod:
            parked.set()
            release.wait(5)

    context.env_service.gate.on_safe_point = park_before_pod
    worker = threading.Thread(target=executor.run_pending, name="bringup")
    worker.start()
    assert parked.wait(5), "the bring-up never reached its safe point"
    assert context.env_service.job_in_flight(ENV) is JobKind.bringup  # the slot is HELD…

    context.departure.check(ENV)  # …so the detector must not judge this env's pod at all

    assert store.read(ENV).issues == []
    assert not _errored(fleet)

    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert naming.pod_name(ENV) in core.pods_named  # the Retry completed; the env is healthy
    assert store.read(ENV).issues == []


def test_a_bringup_that_starts_inside_gate_3_itself_declines_the_verdict(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # Gate 3 is TWO reads of the gate, and their ORDER is the whole mechanism. `job()` bumps the
    # epoch on the worker thread as it takes the slot, so a bring-up that acquires *between* the two
    # reads folds its own bump into the baseline — and then the write half compares an epoch that
    # "never moved" and records anyway. The window is two adjacent statements wide, but the outcome
    # is the worst one in the slice: a durable `error` latched on an env whose pod is alive and
    # running (a recorded error wins over the pod), plus a false page, during the operator's own
    # Retry. Reading the baseline FIRST is what closes it: a job that acquires at or after the
    # baseline lands its bump above it; a job that was already holding the slot is caught by
    # `in_flight`. This test fails if the two reads are swapped back.
    #
    # No task-05 code is needed to reach it: the bring-up is parked at `before_pod`, so the slot is
    # held and the epoch is bumped while the pod is still genuinely absent — exactly the shape
    # create_pod's [delete → recreate] will make routine.
    store = MetadataStore(tmp_path / "zfs")
    core = FakeCoreV1()
    fleet = RecordingFleetHub(store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config, settings, store, core_v1=core, fleet_hub=fleet, executor=executor
    )
    _running(core, context, on_change, store)
    # An `error` env whose pod is still UP (the bring-up failed after create_pod) — the one state in
    # which a Retry legitimately re-stamps the marker under the SAME op instance, so no record gate
    # can decline anything. The job epoch is the only signal left.
    store.append_issue(
        ENV,
        EnvIssue(severity=IssueSeverity.error, title="bring-up failed", time=now()),
    )
    context.env_service.start(ENV)  # the Retry: set_op(start); the bring-up is QUEUED
    context.pod_alive.observe(ENV)  # the still-alive pod re-stamps the marker
    marked_under = store.read(ENV).op_instance
    _evict(core, context)  # …and now the pod is evicted, while the bring-up still sits queued

    parked, release = threading.Event(), threading.Event()

    def park_before_pod(safe_point: SafePoint, _env_id: str) -> None:
        if safe_point is SafePoint.before_pod:
            parked.set()  # slot HELD, epoch bumped — and the pod not yet recreated
            release.wait(5)

    context.env_service.gate.on_safe_point = park_before_pod
    worker = threading.Thread(target=executor.run_pending, name="bringup")

    # The interleave, made deterministic: the worker picks the job up *inside* gate 3 — after its
    # in-flight answer has been computed (still `None`: the job was queued) and before the next
    # statement runs. Whichever of gate 3's two reads happens second sees a world where a bring-up
    # is already holding the slot.
    real_in_flight = context.env_service.job_in_flight

    def in_flight_then_the_worker_wakes(env_id: str) -> Any:
        answer = real_in_flight(env_id)  # None — nothing holds the slot *yet*
        if not parked.is_set():
            worker.start()
            assert parked.wait(5), "the bring-up never reached its safe point"
        return answer  # …the stale answer gate 3 goes on to act upon

    context.env_service.job_in_flight = in_flight_then_the_worker_wakes

    context.departure.check(ENV)  # the confirming read sees the pod absent — it genuinely is

    assert real_in_flight(ENV) is JobKind.bringup  # the slot was PROVABLY held at write time
    assert store.read(ENV).op_instance == marked_under  # and no record gate moved at all
    assert store.read(ENV).issues == []  # …so only the epoch could decline it — and did
    assert not _errored(fleet)

    release.set()  # let the Retry finish: the pod comes back and the env is healthy
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert naming.pod_name(ENV) in core.pods_named
    assert store.read(ENV).issues == []  # nothing was left latched on a running env


def test_a_bringup_that_runs_inside_the_confirming_read_declines_the_verdict(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # Gate 3's real shape. `job_in_flight` is a POINT-IN-TIME answer, and the decision is not a
    # point — it spans a 30 s-bounded apiserver read. A bring-up can be queued (slot: None) when the
    # gate is asked, take the slot while the read is in flight, delete and recreate the pod, and
    # release the slot again — leaving `in_flight` reading None on BOTH sides of the window, as if
    # it had never run. The verdict ("absent") was true when taken and is a lie by the time it
    # lands.
    #
    # This is the env state INVARIANT.md §"The case this does not cover" documents as legitimate,
    # and it is the ONE case where none of the record gates move: an `error` env whose pod is still
    # alive is Retried, so `set_op(start)` clears the marker and the still-alive pod RE-STAMPS it
    # under the SAME op instance. Record-wise, nothing changed. Only the job epoch declines it — and
    # it must, because the pod the read saw missing is the one KubeCoder is recreating right now.
    # Recording here would page the operator during their own Retry and, if the bring-up's
    # clears had already run (they have — it ran to completion), latch a permanent `error` on a
    # healthy env.
    #
    # It is the window task 05's [delete → recreate] will live in, and it is closed BEFORE 05 opens
    # it: here the bring-up simply recreates the pod (today's create_pod), which is enough to make
    # the read stale.
    store = MetadataStore(tmp_path / "zfs")
    core = BlockingReadCore()
    fleet = RecordingFleetHub(store.root)
    executor = DeferredExecutor()
    context, on_change = _hook(
        config, settings, store, core_v1=core, fleet_hub=fleet, executor=executor
    )
    _running(core, context, on_change, store)
    # The env fails AFTER create_pod (reconcile_front_services / the reconcile) — an `error` env
    # whose pod is still up, which is what lets `start()` legitimately proceed against a live pod.
    store.append_issue(
        ENV,
        EnvIssue(severity=IssueSeverity.error, title="bring-up failed", time=now()),
    )

    context.env_service.start(ENV)  # the Retry: set_op(start) clears the marker; bring-up QUEUED
    context.pod_alive.observe(ENV)  # the still-alive pod re-stamps it — under the NEW instance
    marked_under = store.read(ENV).op_instance
    assert store.read(ENV).pod_alive_at is not None
    assert context.env_service.job_in_flight(ENV) is None  # queued: the slot is NOT held

    _evict(core, context)  # …and now the pod is evicted, for real
    watch = threading.Thread(target=lambda: context.departure.check(ENV), name="watch")
    watch.start()
    assert core.in_read.wait(5), "the confirming read never started"

    # The queued bring-up gets picked up and runs to completion INSIDE the read: it takes the slot,
    # recreates the pod, and releases the slot. `in_flight` is None again by the time we look.
    executor.run_pending()
    assert context.env_service.job_in_flight(ENV) is None
    assert naming.pod_name(ENV) in core.pods_named  # the pod is back — the verdict is now a lie
    assert store.read(ENV).op_instance == marked_under  # and NO record gate moved

    core.release.set()
    watch.join(timeout=5)
    assert not watch.is_alive()

    final = store.read(ENV)
    assert final.issues == []  # declined — the pod it was about is being recreated
    assert not _errored(fleet)


# --- the error text is ONE definition (task 04 reuses it) --------------------------------


def test_the_departure_error_is_error_severity_and_carries_the_time() -> None:
    stamp = now()
    error = departure_error(stamp)

    # Slice 103: the entry is an EnvIssue, and its severity is what every gate reads. It is an
    # `error` — a departed pod is a failure, never a warning the env can be brought up past.
    assert error.severity is IssueSeverity.error
    assert error.time == stamp


# --- CT-35: the confirming read logs its outcome, and the TWO incidents are told apart --
#
# This is the single most valuable line in an eviction incident: the read that decides whether a
# durable, LOUD error is latched on an env. Task 06 gave the detector two error records (the corpse
# and the departure) and one WARNING straddling both, naming neither and dropping `restart_reason`
# entirely. The log may not contradict the error card the operator is reading beside it — so the two
# incidents are two lines, and the corpse names the raw token when the controller holds one (this is
# the one surface where dumping it is exactly right; the card is deliberately curated).

DEPARTURE_LOGGER = "kubecoder_controller.departure"


def _logged(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == DEPARTURE_LOGGER]


def test_the_evicted_corpse_line_names_the_eviction_and_dumps_its_token(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35: the corpse incident, with the raw token in the record's ARGS. The error card never
    # dumps it (a tested curation contract) — the LOG is where an operator diagnosing an incident
    # wants it verbatim, and `failed_pod_error`'s docstring promises this line. The token is already
    # in hand (task 06 kept the snapshot precisely so it would be); no pod is re-read for it.
    #
    # `Evicted` is the ONE token the extraction holds that is genuinely about this death (it is
    # pod-level, and an eviction always carries it), so this is the one line that may name a cause.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason="Evicted")
    assert context.cache.get_pod(ENV).restart_reason == "Evicted"  # lifted, as prd lifts it

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error("Evicted", None, error.time)  # the card this line sits beside
    lines = _logged(caplog)
    assert len(lines) == 1  # ONE line: folded, not appended
    assert "Evicted" in (lines[0].args or ())  # the raw token, deferred to the logger
    message = lines[0].getMessage()
    assert "died in place" in message  # the corpse incident…
    assert "went away" not in message  # …and NOT the departure one
    assert "evicted it" in message  # the cause, named — as the card names it
    assert "Evicted" in message


def test_a_surviving_restart_token_is_logged_as_what_it_is_not_as_the_cause_of_death(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35, and the trap `_log_corpse` keeps a survived-restart branch for. `live._restart_reason`
    # lifts a container reason only from `last_state.terminated`: a restart the pod **survived**
    # (here an OOM kill) and not the death that followed — which, with no death token on this corpse
    # (no pod-level reason, no `state.terminated`), the recorder cannot name. Dumping the OOM token
    # is right; captioning it as *the reason Kubernetes gives for this death* is not — it would send
    # the operator chasing a memory limit for a pod that died of something else.
    #
    # So the line must hold both truths at once, exactly as the no-cause card does: the token IS in
    # hand (it rides `PodInfo.restart_reason`), and it names NO cause for the death.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason=None, restarted_with="OOMKilled")
    pod = context.cache.get_pod(ENV)
    assert pod.restart_reason == "OOMKilled"  # the survived-restart token…
    assert pod.death_reason is None  # …and no death token: the death lift reads neither field

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error("OOMKilled", None, error.time)  # the card, for this very pod
    lines = _logged(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "OOMKilled" in (lines[0].args or ())  # still dumped — the log is where that belongs
    assert "OOMKilled" in message
    assert "died in place" in message  # the corpse incident
    assert "no cause for the death" in message  # …and the card's own claim, not its opposite
    assert "earlier restart the pod survived" in message  # what the token actually is
    assert "the only reason Kubernetes gives for it is OOMKilled" not in message  # the false one
    assert "evict" not in message.lower()  # and no guess at an eviction (it would carry `Evicted`)


def test_the_two_token_corpse_log_names_the_terminal_cause_and_dumps_it(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35 + CT-01: a corpse carrying both a pod-level reason and the dead container's own
    # `state.terminated` under it. `live._death_reason` (slice 110) reads the pod-level token, so
    # the corpse reaches this line with a death cause on `death_reason`.
    #
    # The log NAMES the terminal reason and dumps the token verbatim (the log is where dumping
    # belongs, unlike the card). It is the one branch besides the eviction that may caption a token
    # as the cause — because `death_reason` IS the death cause.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason="Shutdown", died_with="ContainerStatusUnknown")
    assert context.cache.get_pod(ENV).death_reason == "Shutdown"  # the pod-level death token

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    assert metadata_store.read(ENV).has_error
    lines = _logged(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "Shutdown" in (lines[0].args or ())  # the raw token, deferred to the logger
    assert "Shutdown" in message  # …and dumped in the line: the log is where that belongs
    assert "died in place" in message  # the corpse incident…
    assert "terminal reason" in message  # …named as the death cause
    assert "did not say" not in message  # never allege a silence
    assert "evict" not in message.lower()  # never guess an eviction this pod cannot have had


def test_a_corpse_with_no_token_at_all_logs_that_the_controller_holds_no_reason(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35: the corpse the controller can say nothing about — no pod-level reason, no container
    # `state.terminated`, no survived-restart token. Both lifts yield `None`, so the log says the
    # controller holds no reason. It may not invent one, may not guess an eviction (which always
    # carries `Evicted` and takes the first branch), and may not claim the cluster was silent — the
    # same mistake 06a took out of the error card. And it may not be omitted: a corpse with no token
    # is still an incident.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _corpse(core, context, reason=None)
    pod = context.cache.get_pod(ENV)
    # nothing lifted, on either question
    assert pod.restart_reason is None and pod.death_reason is None

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    assert metadata_store.read(ENV).has_error
    lines = _logged(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "died in place" in message  # still the corpse incident, still logged
    assert "holds no reason" in message  # what IS true: nothing is in hand
    assert "did not say" not in message  # never allege a silence this module never looked for
    assert "evict" not in message.lower()  # never guess an eviction this pod cannot have had


def test_the_departure_logs_a_different_incident_from_the_corpse(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35: the pod that WENT AWAY — a distinguishable line, not one message with a liveness field
    # doing double duty. A corpse is still present and may name a cause; a departed pod is gone and
    # never can. An operator reading the log must be able to tell which of the two error cards they
    # are about to see.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    _evict(core, context)

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    assert metadata_store.read(ENV).latest_error == departure_error(
        metadata_store.read(ENV).latest_error.time
    )
    lines = _logged(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "went away" in message and "departure error" in message
    assert "died in place" not in message  # the corpse's words, on the departure's line: never
    assert "corpse" not in message


def test_an_alive_confirming_read_says_so(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35, the genuine silence gap: when the read came back ALIVE the detector simply returned and
    # said nothing — yet "I checked, the pod is fine" is exactly the line an operator chasing a
    # phantom eviction needs. Driven through the lossy-cache shape that reaches it in production (a
    # stale DELETED popped the cache slot while the cluster's pod is alive and well).
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    context.cache.set_pod(ENV, None)  # the trigger — and the cluster still has a live pod

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        on_change(ENV)

    assert metadata_store.read(ENV).issues == []  # nothing recorded, and nothing wrong
    lines = _logged(caplog)
    assert len(lines) == 1
    assert "nothing departed" in lines[0].getMessage()
    assert "alive" in lines[0].getMessage()


def test_the_declined_verdict_keeps_its_line(
    config: ControllerConfig,
    settings: Settings,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-35: the world-moved decline already logged (op, marker, error, jobs) and still does — the
    # fold is a SPLIT of the recorded-incident WARNING, not a rewrite of this line. The Stop lands
    # between the record read and the in-lock re-read, exactly as the threading race above proves it
    # can; here it is the deterministic twin, and what it pins is what the operator reads.
    store = MovingStore(tmp_path / "zfs")
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, store, core_v1=core)
    _running(core, context, on_change, store)
    _evict(core, context)  # the pod is genuinely gone — the verdict WILL be "absent"…
    store.arm(EnvOp.stop)  # …but the operator's Stop lands under the confirming read

    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        context.departure.check(ENV)

    assert store.read(ENV).issues == []  # declined, not written
    lines = _logged(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "declined" in message
    assert "recording" not in message  # it recorded nothing, and never says it did


@pytest.mark.parametrize(
    "restart_reason, death_reason",
    [("Evicted", None), (None, "NodeShutdown"), (None, "ContainerStatusUnknown"), (None, None)],
)
def test_the_failed_pod_error_never_dumps_a_raw_kubernetes_token(
    restart_reason: str | None, death_reason: str | None
) -> None:
    # The curation contract (store.py): the recorded detail is what the operator READS — the env's
    # status_reason and the body of the bot's error card — so it is prose, never a raw k8s reason
    # token pasted into a sentence (the log is where the token is dumped, departure.py). The
    # eviction token, a named death token, or nothing at all: none reaches the card verbatim, and
    # the no-cause message still never denies the cluster gave a reason (CT-30d).
    stamp = now()
    error = failed_pod_error(restart_reason, death_reason, stamp)

    assert error.severity is IssueSeverity.error  # a dead pod is a failure, not a warning
    assert error.time == stamp
    assert error.detail.strip()
    for token in (restart_reason, death_reason):
        if token is not None:
            assert token not in error.detail
    assert error == failed_pod_error(restart_reason, death_reason, stamp)  # ONE definition of text


# --- slice 103: the departure gates read an ERROR entry, not a stored entry (CT-32) ------


def test_a_warning_only_env_is_still_a_departure_suspect(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `_suspect`'s no-error clause is the recorder's idempotence latch (one incident → one
    # message). Read as "the list is empty" it would decline an env whose only stored entry is a
    # warning — so a real eviction on an env that had merely been noted as degraded would go
    # unrecorded, and the operator's card would explain nothing. A warning latches nothing.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)
    metadata_store.append_issue(
        ENV, EnvIssue(severity=IssueSeverity.warning, title="a service was dropped")
    )

    _evict(core, context)
    on_change(ENV)

    meta = metadata_store.read(ENV)
    assert meta.has_error  # the departure WAS recorded…
    assert meta.latest_error == departure_error(meta.latest_error.time)
    assert meta.issues[0].severity is IssueSeverity.warning  # …appended beneath the warning


# --- slice 190: the boot list-and-watch is not evidence that anything departed -----------


def test_the_boot_burst_takes_no_verdict_off_a_re_delivered_survivor(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # #735, the incident's own shape: a node roll takes the env pods AND the controller, and the
    # replacement controller's watch opens with a list-and-watch that hands back every object that
    # SURVIVED — here the env's Service — as a synthetic ADDED. That burst says "this exists", not
    # "your pod left", and a departure recorded off it latches an error that makes the boot
    # stuck-env pass decline the bring-back forever. So: no verdict, and the marker the bring-back
    # selects on is still there for it to select with.
    core = CountingCoreV1()
    pre_roll, pre_roll_hook = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, pre_roll, pre_roll_hook, metadata_store)  # the marker, as the roll found it
    _evict(core, pre_roll)  # the drain: the pod is gone from the cluster
    core.services = [_service_obj()]  # the Service is not, and the boot LIST returns it
    core.pod_reads = 0

    fleet = RecordingFleetHub(metadata_store.root)
    boot, _boot_hook = _hook(
        config, settings, metadata_store, core_v1=core, fleet_hub=fleet, booting=True
    )
    boot.watch.on_event("services", {"type": "ADDED", "object": _service_obj()})

    meta = metadata_store.read(ENV)
    assert meta.issues == []
    assert meta.pod_alive_at is not None  # the bring-back's evidence, intact
    assert not _errored(fleet)
    assert core.pod_reads == 0  # suppressed AHEAD of the apiserver, not after it


def test_the_boot_window_closes_on_a_call_and_the_next_departure_records(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The window must close on its own — the lifespan closes it once the boot stuck-env pass has
    # returned (app.py) — and not on the next event, or a fleet that goes quiet the instant boot
    # ends would leave the detector disarmed for as long as it stayed quiet. Here nothing arrives
    # from the cluster between the two hook entries: the close is the only thing that happens.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(
        config, settings, metadata_store, core_v1=core, fleet_hub=fleet, booting=True
    )
    _running(core, context, on_change, metadata_store)
    _evict(core, context)

    on_change(ENV)  # inside the window: nothing recorded, whatever the cluster says
    assert metadata_store.read(ENV).issues == []
    assert not _errored(fleet)

    context.departure.close_boot_window()  # what the lifespan does after the stuck-env pass

    on_change(ENV)  # the first event that carries a genuine departure, on a quiet fleet
    meta = metadata_store.read(ENV)
    assert meta.has_error
    assert meta.latest_error == departure_error(meta.latest_error.time)
    assert _errored(fleet)


def test_the_boot_burst_takes_no_eviction_verdict_off_a_corpse_either(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The corpse arm rides the same suppression, deliberately: the departure and the eviction are
    # ONE decision procedure (departure.py), and a second, unguarded path for the corpse would have
    # to re-derive every suppression this one has. The env is not hidden meanwhile — it reads
    # `error` off the failed phase exactly as it did before this module existed — it is only mute,
    # and it gains its explanation on the first hook entry after the window closes.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, booting=True)
    _running(core, context, on_change, metadata_store)
    _corpse(core, context)

    on_change(ENV)

    assert metadata_store.read(ENV).issues == []  # mute…
    assert context.store.get(ENV).status is EnvStatus.error  # …but not hidden

    context.departure.close_boot_window()
    on_change(ENV)

    assert metadata_store.read(ENV).has_error  # the explanation, one event late


def test_the_boot_burst_still_runs_everything_else_on_the_hook(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The suppression is the departure check's alone. Every other thing the composed hook does on
    # that burst — stamp the pod-alive marker, stamp the last-Ready watermark, reconcile the env's
    # projection, poke the notification manager — happens exactly as it does on any other event;
    # the boot backfills those observations depend on are what makes the stuck-env pass judge from
    # a warm world in the first place.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, _on_change = _hook(
        config, settings, metadata_store, core_v1=core, fleet_hub=fleet, booting=True
    )
    poked: list[str] = []
    context.notifications.on_env_changed = poked.append  # type: ignore[method-assign]
    write_env(metadata_store, ENV, REPO, op=EnvOp.start, manifest=MANIFEST)
    pod = _live(core, context)

    context.watch.on_event("pods", {"type": "ADDED", "object": pod})

    meta = metadata_store.read(ENV)
    assert meta.pod_alive_at is not None  # the pod-alive marker
    assert meta.restarts_at_last_ready is not None  # the last-Ready watermark
    assert fleet.transitions(ENV) == [EnvStatus.running]  # the reconcile published
    assert poked == [ENV]  # the notification poke


# --- slice 217: the drain's eviction is PLANNED (#859) -----------------------------------
#
# A scheduled node roll drains srvk8s4 through the Eviction API, and the API server stamps
# `DisruptionTarget/EvictionByEvictionAPI` on the pod before it issues the delete — so the very
# first terminating event the detector sees already carries it (verified on prd, v1.35.6). That
# departure is the one this module records nothing for: the record is left exactly as it stands —
# the record the stuck-env pass re-drives an env from. The branch keys on the REASON: a
# node-pressure eviction carries the same condition under `TerminationByKubelet` and keeps every
# one of today's verdicts.

EVICTION_API = "EvictionByEvictionAPI"
BY_KUBELET = "TerminationByKubelet"


def test_a_drains_eviction_records_nothing_and_leaves_the_record_untouched(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The incident, at the event it was recorded on: the pod is Terminating and says who took it.
    # Nothing is written at ANY severity (the ruling: no message is needed — the operator knows
    # about the roll), and the four facts the stuck-env pass re-drives on are left as they were —
    # a bring-up op, no error, the marker, and an `op_set_at` the pass measures its grace from.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store, op=EnvOp.start)
    before = metadata_store.read(ENV)

    drained = seed_pod(core, ENV, deleting=True, ready=False, disrupted_by=EVICTION_API)
    assert context.cache.get_pod(ENV) is not None
    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        context.watch.on_event("pods", {"type": "MODIFIED", "object": drained})

    meta = metadata_store.read(ENV)
    assert meta.issues == []  # no error, and no warning either
    assert meta.pod_alive_at == before.pod_alive_at  # the marker stands
    assert meta.op is before.op and meta.op_set_at == before.op_set_at  # so does the op
    assert not _errored(fleet)
    lines = _logged(caplog)
    assert len(lines) == 1  # the log is the only surface a planned eviction reaches
    message = lines[0].getMessage()
    assert "PLANNED eviction" in message
    assert EVICTION_API in message  # the raw reason, where a raw token belongs
    assert "recording nothing and leaving the marker" in message
    assert "recording the departure error" not in message


def test_a_node_pressure_corpse_still_errors_though_it_carries_the_same_condition(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other eviction flavour, with BOTH of its tokens: the pod-level `Evicted` on the corpse and
    # the same `DisruptionTarget` condition the drain carries — under `TerminationByKubelet`. A
    # branch keyed on the condition's presence would go silent here and leave a node that ran out of
    # memory looking like a scheduled roll.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store)

    corpse = seed_pod(
        core, ENV, phase="Failed", ready=False, reason="Evicted", disrupted_by=BY_KUBELET
    )
    core.pods_named[naming.pod_name(ENV)] = corpse
    context.cache.set_pod(ENV, live_pod_from_obj(corpse))
    assert context.cache.get_pod(ENV).disruption_reason == BY_KUBELET  # lifted, as prd lifts it
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == failed_pod_error("Evicted", None, error.time)  # today's verdict, word for word
    assert context.store.get(ENV).status is EnvStatus.error


@pytest.mark.parametrize("reason", [BY_KUBELET, "PreemptionByScheduler", "DeletionByTaintManager"])
def test_a_departing_pod_disrupted_for_any_other_reason_still_errors(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, reason: str
) -> None:
    # Every other `DisruptionTarget` reason keeps the departure error. Only the Eviction API's own
    # reason is the one the operator ruled a planned action, and only it is special-cased.
    core = FakeCoreV1()
    context, _on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, _on_change, metadata_store)

    disrupted = seed_pod(core, ENV, deleting=True, ready=False, disrupted_by=reason)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": disrupted})

    error = metadata_store.read(ENV).latest_error
    assert error == departure_error(error.time)
    assert context.store.get(ENV).status is EnvStatus.error


def test_the_drains_delete_moments_later_records_nothing_either(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The incident's own sequence, and the reason the classification alone does not survive it: the
    # `DisruptionTarget` condition is readable only while the pod OBJECT is, and the drain deletes
    # it seconds after evicting it. So the pod's own DELETED re-enters the detector with the marker
    # still present and no error latched, the confirming read 404s, and nothing is left to read the
    # eviction off. What carries the verdict across that delete is the memory of it.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context, on_change = _hook(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    _running(core, context, on_change, metadata_store, op=EnvOp.start)
    before = metadata_store.read(ENV)

    drained = seed_pod(core, ENV, deleting=True, ready=False, disrupted_by=EVICTION_API)
    with caplog.at_level(logging.INFO, logger=DEPARTURE_LOGGER):
        context.watch.on_event("pods", {"type": "MODIFIED", "object": drained})
        _evict(core, context)  # the grace ends: the object goes, and its condition with it
        context.watch.on_event("pods", {"type": "DELETED", "object": drained})

    meta = metadata_store.read(ENV)
    assert meta.issues == []  # the whole point: the record comes out of a node roll untouched
    assert meta.pod_alive_at == before.pod_alive_at  # so the stuck-env pass still has its evidence
    assert meta.op is before.op and meta.op_set_at == before.op_set_at
    assert not _errored(fleet)
    lines = [r.getMessage() for r in _logged(caplog)]
    assert len(lines) == 2  # one per event, and neither of them an error
    assert "PLANNED eviction" in lines[0] and EVICTION_API in lines[0]
    # The second says it decided off the REMEMBERED verdict, on a read that found nothing at all —
    # which is what distinguishes this from the classification firing twice.
    assert "already classified for this op" in lines[1]
    assert str(PodLiveness.absent) in lines[1]


def test_a_departure_under_a_later_op_is_an_incident_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The memory's lifetime is the op INSTANCE it was taken under, and the bring-back is what ends
    # it: the stuck-env pass's Start moves the instance (`set_op` refreshes `op_set_at`, so the op
    # returning to `start` is a different instance), the env comes back, and the next uncommanded
    # departure is a first incident again. A verdict that outlived its op would silence the env for
    # the rest of the process's life.
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store, op=EnvOp.start)
    drained = seed_pod(core, ENV, deleting=True, ready=False, disrupted_by=EVICTION_API)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": drained})
    classified_under = metadata_store.read(ENV).op_instance
    assert metadata_store.read(ENV).issues == []

    brought_back = metadata_store.set_op(ENV, EnvOp.start)  # the pass's re-drive
    assert brought_back.op_instance != classified_under  # the same op VALUE, a new instance
    _live(core, context)
    on_change(ENV)
    assert metadata_store.read(ENV).pod_alive_at is not None  # re-marked under the NEW instance

    _evict(core, context)  # and now a departure the Eviction API does not explain
    on_change(ENV)

    error = metadata_store.read(ENV).latest_error
    assert error == departure_error(error.time)
    assert context.store.get(ENV).status is EnvStatus.error


def test_the_remembered_verdict_belongs_to_the_env_it_was_taken_for(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A drain evicts every env on the node, but it explains only the pods that carried the
    # condition: an env whose pod went away for its own reasons still errors, while the verdict for
    # the env beside it is in memory.
    other = "pvginkel-other-def456"
    core = FakeCoreV1()
    context, on_change = _hook(config, settings, metadata_store, core_v1=core)
    _running(core, context, on_change, metadata_store, op=EnvOp.start)
    drained = seed_pod(core, ENV, deleting=True, ready=False, disrupted_by=EVICTION_API)
    context.watch.on_event("pods", {"type": "MODIFIED", "object": drained})

    write_env(metadata_store, other, REPO, op=EnvOp.start, manifest=MANIFEST)
    context.cache.set_pod(other, live_pod_from_obj(seed_pod(core, other)))
    on_change(other)
    assert metadata_store.read(other).pod_alive_at is not None
    core.delete_namespaced_pod(naming.pod_name(other), "kubecoder-prd")
    context.cache.set_pod(other, None)
    on_change(other)

    assert metadata_store.read(ENV).issues == []
    error = metadata_store.read(other).latest_error
    assert error == departure_error(error.time)
