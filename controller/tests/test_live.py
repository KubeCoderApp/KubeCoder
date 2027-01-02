"""Involuntary-restart reason extraction (slice 007, CT-07).

``live_pod_from_obj`` reads the restart reason + exit code from a pod's container statuses
(snake_case k8s-client keys) and the pod-level ``Evicted`` reason. A clean pod (clean exit
or no termination) carries no reason.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kubecoder_contracts import (
    EditorState,
    EditorStatus,
    EnvActivity,
    HttpsState,
    HttpsStatus,
    ImageCarrierKind,
    Manifest,
    SshdState,
    SshdStatus,
    TunnelState,
    TunnelStatus,
    WorkerStatus,
)
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.constants import (
    CATALOG_IMAGE_VOLUMES_ANNOTATION,
    CATALOG_IMAGES_ANNOTATION,
    DEPLOYMENT_ID_ANNOTATION,
    OVERFLOW_LEASE_ANNOTATION,
    SECRET_CHECKSUMS_ANNOTATION,
)
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.image_digests import PinnedImage
from kubecoder_controller.live import (
    FAILED_PHASES,
    ContainerTermination,
    CrashLoop,
    DigestPin,
    LivePod,
    PodLiveness,
    WorkerStatusCache,
    crash_loop_kind,
    live_pod_from_obj,
    pod_liveness,
    pod_liveness_from_obj,
)
from kubecoder_controller.metadata import ReadyWatermark
from kubecoder_controller.podcomposer import PodComposer

from .conftest import SAMPLE_CONFIG, SAMPLE_DEPLOYMENT_ID, fake_secret_catalog


def _status(env_id: str) -> WorkerStatus:
    return WorkerStatus(
        env_id=env_id,
        phase="ready",
        code_tunnel=TunnelStatus(state=TunnelState.inactive),
        sshd=SshdStatus(state=SshdState.disabled),
        editor=EditorStatus(state=EditorState.starting),
        https=HttpsStatus(state=HttpsState.disabled),
        setup_final=False,
        activity=EnvActivity(in_use=False),
    )


def _pod(
    *,
    phase: str = "Running",
    ready: bool = True,
    ready_since: str | None = None,
    initialized_since: str | None = None,
    container_statuses: list[dict] | None = None,
    init_container_statuses: list[dict] | None = None,
    reason: str | None = None,
    extra_conditions: list[dict] | None = None,
) -> dict:
    status: dict = {
        "phase": phase,
        "conditions": [
            {
                "type": "Ready",
                "status": "True" if ready else "False",
                "last_transition_time": ready_since,
            },
            # Every real pod carries this one too, and the crash-loop count reads it: it defaults to
            # the same instant as Ready — the pod that has been not-Ready since it was initialized —
            # and a caller moves it back to build a pod that has served since.
            {
                "type": "Initialized",
                "status": "True",
                "last_transition_time": initialized_since or ready_since,
            },
            *(extra_conditions or []),
        ],
        "container_statuses": container_statuses or [],
    }
    if init_container_statuses is not None:
        status["init_container_statuses"] = init_container_statuses
    if reason is not None:
        status["reason"] = reason
    return {"metadata": {}, "status": status, "spec": {}}


def test_oomkilled_carries_reason_and_exit_code() -> None:
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {"reason": "OOMKilled", "exit_code": 137},
                },
            }
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "OOMKilled"
    assert live.restart_exit_code == 137
    assert live.restart_count == 1


def test_container_error_nonzero_exit_carries_reason() -> None:
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 3,
                "last_state": {"terminated": {"reason": "Error", "exit_code": 1}},
            }
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "Error"
    assert live.restart_exit_code == 1


def test_crashloopbackoff_waiting_carries_reason_no_exit() -> None:
    pod = _pod(
        ready=False,
        container_statuses=[
            {
                "restart_count": 5,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            }
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "CrashLoopBackOff"
    assert live.restart_exit_code is None


def test_evicted_pod_carries_reason() -> None:
    pod = _pod(phase="Failed", ready=False, reason="Evicted")
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "Evicted"
    assert live.restart_exit_code is None


def test_clean_pod_carries_no_reason() -> None:
    # No termination at all.
    assert live_pod_from_obj(_pod()).restart_reason is None
    # A clean exit (exit 0) → no reason.
    clean_exit = _pod(
        container_statuses=[
            {
                "restart_count": 0,
                "last_state": {"terminated": {"reason": "Completed", "exit_code": 0}},
            }
        ]
    )
    live = live_pod_from_obj(clean_exit)
    assert live.restart_reason is None
    assert live.restart_exit_code is None


def test_error_reason_is_involuntary_even_without_exit_code() -> None:
    # A present, non-Completed reason is involuntary even when no exit_code is reported.
    pod = _pod(
        container_statuses=[{"restart_count": 2, "last_state": {"terminated": {"reason": "Error"}}}]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "Error"
    assert live.restart_exit_code is None


def test_completed_reason_is_clean_even_without_exit_code() -> None:
    pod = _pod(
        container_statuses=[
            {"restart_count": 0, "last_state": {"terminated": {"reason": "Completed"}}}
        ]
    )
    assert live_pod_from_obj(pod).restart_reason is None


def test_multi_container_active_backoff_preferred_over_clean_terminated() -> None:
    pod = _pod(
        ready=False,
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {"terminated": {"reason": "Completed", "exit_code": 0}},
            },
            {
                "restart_count": 4,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            },
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "CrashLoopBackOff"
    # restart_count still sums across all containers.
    assert live.restart_count == 5


def test_multi_container_most_recent_terminated_wins() -> None:
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "Error",
                        "exit_code": 1,
                        "finished_at": "2026-06-20T10:00:00+00:00",
                    }
                },
            },
            {
                "restart_count": 2,
                "last_state": {
                    "terminated": {
                        "reason": "OOMKilled",
                        "exit_code": 137,
                        "finished_at": "2026-06-20T11:00:00+00:00",
                    }
                },
            },
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "OOMKilled"
    assert live.restart_exit_code == 137
    assert live.restart_count == 3


def test_most_recent_terminated_wins_across_mixed_timestamp_formats() -> None:
    # finished_at parsed to a datetime, tolerating a trailing Z, so the later one wins
    # regardless of the formatting offset the client used.
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "OOMKilled",
                        "exit_code": 137,
                        "finished_at": "2026-06-20T11:00:00Z",
                    }
                },
            },
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "Error",
                        "exit_code": 1,
                        "finished_at": "2026-06-20T10:00:00+00:00",
                    }
                },
            },
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "OOMKilled"
    assert live.restart_exit_code == 137


def test_most_recent_terminated_with_datetime_objects_wins() -> None:
    # The k8s model client hands finished_at back as a datetime; ordering still holds.
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "Error",
                        "exit_code": 1,
                        "finished_at": datetime(2026, 6, 20, 10, tzinfo=UTC),
                    }
                },
            },
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "OOMKilled",
                        "exit_code": 137,
                        "finished_at": datetime(2026, 6, 20, 11, tzinfo=UTC),
                    }
                },
            },
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "OOMKilled"
    assert live.restart_exit_code == 137


def test_terminated_with_missing_finished_at_is_deterministic() -> None:
    # A mix where one non-clean terminated lacks finished_at must not crash and must pick a
    # deterministic result: the first-seen involuntary container wins and is never displaced
    # by a later candidate whose timestamp can't be compared.
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "last_state": {
                    "terminated": {
                        "reason": "Error",
                        "exit_code": 1,
                        "finished_at": "2026-06-20T10:00:00+00:00",
                    }
                },
            },
            {
                "restart_count": 1,
                "last_state": {"terminated": {"reason": "OOMKilled", "exit_code": 137}},
            },
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "Error"
    assert live.restart_exit_code == 1


# --- slice 031: raw waiting-reason + image extraction (TS-04) ---------------------------


def test_main_container_pulling_carries_reason_and_image() -> None:
    # TS-04-01: a not-ready main container in state.waiting=Pulling surfaces the raw reason +
    # the container's image (raw extraction — no curation here).
    pod = _pod(
        ready=False,
        container_statuses=[
            {
                "image": "registry:5000/foo:latest",
                "state": {"waiting": {"reason": "Pulling"}},
            }
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.waiting_reason == "Pulling"
    assert live.waiting_image == "registry:5000/foo:latest"


def test_main_container_image_pull_failures_carry_raw_token_and_image() -> None:
    # TS-04-02: ImagePullBackOff and ErrImagePull both surface the raw token + the image.
    for token in ("ImagePullBackOff", "ErrImagePull"):
        pod = _pod(
            ready=False,
            container_statuses=[
                {
                    "image": "registry:5000/bar:1.2",
                    "state": {"waiting": {"reason": token}},
                }
            ],
        )
        live = live_pod_from_obj(pod)
        assert live.waiting_reason == token
        assert live.waiting_image == "registry:5000/bar:1.2"


def test_init_container_pull_is_scanned() -> None:
    # TS-04-03: an image-pull waiting reason sitting on an INIT container status is picked up
    # (init containers are scanned before main containers).
    pod = _pod(
        ready=False,
        init_container_statuses=[
            {
                "image": "registry:5000/init:latest",
                "state": {"waiting": {"reason": "Pulling"}},
            }
        ],
        container_statuses=[{"image": "registry:5000/main:latest", "state": {}}],
    )
    live = live_pod_from_obj(pod)
    assert live.waiting_reason == "Pulling"
    assert live.waiting_image == "registry:5000/init:latest"


def test_container_creating_carries_reason_without_image() -> None:
    # TS-04-04: ContainerCreating / PodInitializing carry the raw reason; the image is None
    # (k8s reports no image on those waiting states).
    for token in ("ContainerCreating", "PodInitializing"):
        pod = _pod(
            ready=False,
            container_statuses=[{"state": {"waiting": {"reason": token}}}],
        )
        live = live_pod_from_obj(pod)
        assert live.waiting_reason == token
        assert live.waiting_image is None


_DIGEST_IMAGE = "registry:5000/foo@sha256:" + "a" * 64


def _digest_pulling_pod(annotation: str | None) -> dict:
    pod = _pod(
        ready=False,
        init_container_statuses=[
            {
                "name": "postgres",
                "image": _DIGEST_IMAGE,
                "state": {"waiting": {"reason": "Pulling"}},
            }
        ],
    )
    if annotation is not None:
        pod["metadata"]["annotations"] = {CATALOG_IMAGES_ANNOTATION: annotation}
    return pod


def test_a_digest_composed_container_is_reported_by_its_catalog_image() -> None:
    # Slice 231 (D274): the status carries the digest the composer pinned; the waiting image is
    # the repository and tag the catalog wrote, read back off the composer's annotation.
    annotation = json.dumps({"postgres": "registry:5000/foo:latest"})
    live = live_pod_from_obj(_digest_pulling_pod(annotation))
    assert live.waiting_reason == "Pulling"
    assert live.waiting_image == "registry:5000/foo:latest"


@pytest.mark.parametrize("annotation", [None, "{not json", json.dumps({"other": "x:1"})])
def test_a_container_the_annotation_does_not_name_reports_its_status_image(annotation) -> None:
    assert live_pod_from_obj(_digest_pulling_pod(annotation)).waiting_image == _DIGEST_IMAGE


def test_ready_pod_carries_no_waiting_reason() -> None:
    # TS-04-05: a ready/running pod with no waiting container has no waiting source.
    live = live_pod_from_obj(_pod())
    assert live.waiting_reason is None
    assert live.waiting_image is None


# --- slice 110: death/terminal-reason extraction (#211, CT-07/CT-12) -------------------
#
# A SEPARATE signal from restart_reason: it reads the just-died container's `state.terminated`
# (not `last_state.terminated`, the survived-restart source) plus the pod-level `status.reason`
# tokens a corpse carries beyond `Evicted`. restart_reason and the restart fingerprint must be
# byte-for-byte unchanged by it (a death never advances the environment.restarted trigger).


def test_corpse_container_terminated_carries_death_reason_and_exit_code() -> None:
    # The just-died container's state.terminated is the death source (reason + exit code).
    pod = _pod(
        phase="Failed",
        ready=False,
        container_statuses=[
            {"restart_count": 0, "state": {"terminated": {"reason": "Error", "exit_code": 137}}}
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.death_reason == "Error"
    assert live.death_exit_code == 137
    # restart_reason reads last_state.terminated, not state.terminated → unchanged (None here).
    assert live.restart_reason is None
    assert live.restart_exit_code is None


def test_pod_level_token_wins_over_container_terminal() -> None:
    # A corpse carrying BOTH: a pod-level status.reason (the pod-wide cause) and the dead
    # container's own state.terminated under it (only a fallout). Precedence: pod-level wins. The
    # lift is token-agnostic, so the pair below is illustrative rather than a shape to expect.
    pod = _pod(
        phase="Failed",
        ready=False,
        reason="Shutdown",
        container_statuses=[{"state": {"terminated": {"reason": "ContainerStatusUnknown"}}}],
    )
    live = live_pod_from_obj(pod)
    assert live.death_reason == "Shutdown"
    assert live.death_exit_code is None


def test_admission_reject_pod_level_token_is_the_death_reason() -> None:
    # An admission reject carries only a pod-level status.reason (the container never ran).
    for token in ("NodeAffinity", "UnexpectedAdmissionError"):
        live = live_pod_from_obj(_pod(phase="Failed", ready=False, reason=token))
        assert live.death_reason == token
        assert live.death_exit_code is None


def test_evicted_pod_death_field_does_not_duplicate_evicted() -> None:
    # CT-07: Evicted stays restart_reason's own branch; the death field never re-reports it.
    live = live_pod_from_obj(_pod(phase="Failed", ready=False, reason="Evicted"))
    assert live.restart_reason == "Evicted"  # unchanged
    assert live.restart_exit_code is None
    assert live.death_reason is None
    assert live.death_exit_code is None


def test_survived_restart_pod_has_restart_reason_but_no_death() -> None:
    # CT-07: a pod running now that survived an OOMKill — restart_reason lifts the survived token
    # off last_state.terminated; the death field is None because state.terminated is absent (the
    # pod is not dead). The two signals must not be conflated.
    pod = _pod(
        container_statuses=[
            {
                "restart_count": 1,
                "state": {"running": {"started_at": "2026-06-20T12:00:00Z"}},
                "last_state": {"terminated": {"reason": "OOMKilled", "exit_code": 137}},
            }
        ]
    )
    live = live_pod_from_obj(pod)
    assert live.restart_reason == "OOMKilled"  # unchanged
    assert live.restart_exit_code == 137
    assert live.death_reason is None
    assert live.death_exit_code is None


def test_clean_completed_terminated_is_not_a_death_cause() -> None:
    # CT-12: a clean stop (Completed / exit 0) in state.terminated reuses the involuntary guard →
    # not a death cause.
    pod = _pod(
        phase="Failed",
        ready=False,
        container_statuses=[{"state": {"terminated": {"reason": "Completed", "exit_code": 0}}}],
    )
    live = live_pod_from_obj(pod)
    assert live.death_reason is None
    assert live.death_exit_code is None


def test_missing_fields_yield_no_death_reason() -> None:
    # CT-12 non-regression: no container_statuses, no pod-level reason → (None, None).
    empty = live_pod_from_obj(_pod())
    assert empty.death_reason is None
    assert empty.death_exit_code is None
    # A state.terminated with neither reason nor exit code is treated as clean → None, never raises.
    partial = live_pod_from_obj(
        _pod(phase="Failed", ready=False, container_statuses=[{"state": {"terminated": {}}}])
    )
    assert partial.death_reason is None
    assert partial.death_exit_code is None


def test_death_field_does_not_disturb_the_restart_facts() -> None:
    # CT-07: a corpse carrying a death cause but no survived-restart token leaves the three restart
    # facts at (count, None, None) — the extraction never lifts the death field onto them, so a
    # death cannot look like a restart to the client that watches those fields move.
    pod = _pod(
        phase="Failed",
        ready=False,
        container_statuses=[
            {"restart_count": 0, "state": {"terminated": {"reason": "Error", "exit_code": 1}}}
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.death_reason == "Error"
    assert live.death_exit_code == 1
    assert (live.restart_count, live.restart_reason, live.restart_exit_code) == (0, None, None)


def test_death_reason_lifted_from_model_object_shape() -> None:
    # Mirrors the deployment-stamp test: the death field reads a V1Pod model object (attributes,
    # through the state.terminated path) exactly as it reads a dict. A dict-only walk would pass the
    # fake and read nothing against the real cluster.
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(
            phase="Failed",
            reason=None,
            conditions=[],
            container_statuses=[
                SimpleNamespace(
                    restart_count=0,
                    state=SimpleNamespace(terminated=SimpleNamespace(reason="Error", exit_code=1)),
                    last_state=SimpleNamespace(terminated=None),
                )
            ],
        ),
        spec=SimpleNamespace(node_name="srvk8s4"),
    )
    live = live_pod_from_obj(as_model)
    assert live.death_reason == "Error"
    assert live.death_exit_code == 1


# --- slice 110: pod-level unschedulable signal + container wedge reasons (#211, T2) ----
#
# A pure, instantaneous blocking signal derived from the live pod alone (no clock, no storage) so
# the terminal-waiting predicate (task 04) can classify a wedged-Pending pod without violating D046
# purity. The pod-level unschedulable lift is DISTINCT from the container `waiting_reason` — a
# different location on the pod object.


def test_unschedulable_pod_carries_unschedulable_signal() -> None:
    # A Pending pod the scheduler cannot place (affinity/taint/resources) carries a pod-level
    # PodScheduled=False/reason=Unschedulable condition → the new field is truthy.
    pod = _pod(
        phase="Pending",
        ready=False,
        extra_conditions=[{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}],
    )
    assert live_pod_from_obj(pod).unschedulable is True


def test_scheduled_pod_is_not_unschedulable() -> None:
    # No PodScheduled condition at all (a normally-scheduling pod) → falsy.
    assert live_pod_from_obj(_pod()).unschedulable is False
    # An already-scheduled pod (PodScheduled=True) → falsy.
    scheduled = _pod(extra_conditions=[{"type": "PodScheduled", "status": "True", "reason": ""}])
    assert live_pod_from_obj(scheduled).unschedulable is False


def test_pod_scheduled_false_with_other_reason_is_not_unschedulable() -> None:
    # PodScheduled=False for a DIFFERENT reason (a deliberate scheduling gate) is not a wedge — the
    # reason gate keeps SchedulingGated out of the signal.
    gated = _pod(
        phase="Pending",
        ready=False,
        extra_conditions=[{"type": "PodScheduled", "status": "False", "reason": "SchedulingGated"}],
    )
    assert live_pod_from_obj(gated).unschedulable is False


def test_missing_conditions_yield_not_unschedulable() -> None:
    # No status.conditions at all → falsy, through _get, never raises.
    assert live_pod_from_obj({"status": {"phase": "Pending"}}).unschedulable is False
    assert live_pod_from_obj({}).unschedulable is False


def test_container_wedge_reasons_carry_raw_waiting_reason() -> None:
    # The pin task 04 depends on: the non-pull container blocking reasons surface verbatim on
    # waiting_reason (the first waiting container's raw state.waiting.reason), so the terminal set
    # can match them raw. No unschedulable condition here → that field stays falsy.
    for token in ("CreateContainerConfigError", "CreateContainerError", "InvalidImageName"):
        pod = _pod(
            phase="Pending",
            ready=False,
            container_statuses=[
                {"image": "registry:5000/foo:latest", "state": {"waiting": {"reason": token}}}
            ],
        )
        live = live_pod_from_obj(pod)
        assert live.waiting_reason == token
        assert live.unschedulable is False


def test_unschedulable_lifted_from_model_object_shape() -> None:
    # Mirrors the deployment-stamp / death tests: the field reads a V1Pod model object (attributes,
    # through status.conditions) exactly as it reads a dict. A dict-only walk would pass the fake
    # and read nothing against the real cluster.
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(
            phase="Pending",
            reason=None,
            conditions=[
                SimpleNamespace(type="Ready", status="False", reason="PodFailed"),
                SimpleNamespace(type="PodScheduled", status="False", reason="Unschedulable"),
            ],
            container_statuses=[],
        ),
        spec=SimpleNamespace(node_name=None),
    )
    assert live_pod_from_obj(as_model).unschedulable is True


def test_unschedulable_lift_does_not_disturb_other_fields() -> None:
    # Regression: the new lift leaves ready, waiting_reason/image, restart_reason and the death
    # field exactly as they read without it. A pod that is unschedulable AND has no container yet
    # reads only the pod-level signal.
    pod = _pod(
        phase="Pending",
        ready=False,
        extra_conditions=[{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}],
    )
    live = live_pod_from_obj(pod)
    assert live.unschedulable is True
    assert live.ready is False
    assert live.waiting_reason is None
    assert live.waiting_image is None
    assert live.restart_reason is None
    assert live.restart_exit_code is None
    assert live.death_reason is None
    assert live.death_exit_code is None
    # A plain ready pod is untouched by the new lift.
    healthy = live_pod_from_obj(_pod())
    assert healthy.unschedulable is False
    assert healthy.ready is True


# --- slice 217: the deliberate-disruption reason (#859) --------------------------------
#
# Kubernetes' own record that it took the pod away ON PURPOSE. Lifted as the raw REASON, because
# both eviction flavours carry the same `DisruptionTarget` condition and only the reason tells a
# drain (the Eviction API) from a node-pressure eviction — which is the whole of the departure
# detector's planned branch.


def test_the_eviction_api_reason_is_lifted_verbatim() -> None:
    # The drain's signal, as prd writes it (v1.35.6): the condition rides the pod for the whole of
    # its grace period, beside the deletion timestamp.
    drained = _pod(
        ready=False,
        extra_conditions=[
            {
                "type": "DisruptionTarget",
                "status": "True",
                "reason": "EvictionByEvictionAPI",
                "message": "Eviction API: evicting",
            }
        ],
    )
    assert live_pod_from_obj(drained).disruption_reason == "EvictionByEvictionAPI"


def test_the_node_pressure_reason_rides_the_same_condition() -> None:
    # Why this is a reason and not a boolean: the corpse a node-pressure eviction leaves carries the
    # SAME condition, under a different reason — and it must stay an error.
    corpse = _pod(
        phase="Failed",
        ready=False,
        reason="Evicted",
        extra_conditions=[
            {"type": "DisruptionTarget", "status": "True", "reason": "TerminationByKubelet"}
        ],
    )
    live = live_pod_from_obj(corpse)
    assert live.disruption_reason == "TerminationByKubelet"
    assert live.restart_reason == "Evicted"  # the pod-level token, undisturbed by the new lift


def test_a_pod_nothing_deliberately_disrupted_carries_no_reason() -> None:
    # A healthy pod, a pod carrying other conditions, and a pod with no status block at all: the
    # plain `kubectl delete pod` writes no such condition, which is what makes its absence a fact.
    assert live_pod_from_obj(_pod()).disruption_reason is None
    gated = _pod(
        extra_conditions=[{"type": "PodScheduled", "status": "False", "reason": "SchedulingGated"}]
    )
    assert live_pod_from_obj(gated).disruption_reason is None
    assert live_pod_from_obj({"status": {"phase": "Running"}}).disruption_reason is None
    assert live_pod_from_obj({}).disruption_reason is None


def test_the_disruption_reason_is_lifted_from_a_model_object_shape() -> None:
    # As with the unschedulable lift: a dict-only walk would pass the fake and read nothing at all
    # against the cluster, where the client hands back a V1Pod.
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None, deletion_timestamp="2026-09-06T04:17:01Z"),
        status=SimpleNamespace(
            phase="Running",
            reason=None,
            conditions=[
                SimpleNamespace(type="Ready", status="True", reason=None),
                SimpleNamespace(
                    type="DisruptionTarget", status="True", reason="EvictionByEvictionAPI"
                ),
            ],
            container_statuses=[],
        ),
        spec=SimpleNamespace(node_name="srvk8s4"),
    )
    live = live_pod_from_obj(as_model)
    assert live.disruption_reason == "EvictionByEvictionAPI"
    assert live.deleting is True  # the drain's other half, unchanged


# --- slice 044: WorkerStatusCache (TS-01) ----------------------------------------------


def test_worker_status_cache_set_get_roundtrip() -> None:
    # TS-01-01: set then get returns the exact WorkerStatus.
    cache = WorkerStatusCache()
    status = _status("e-1")
    cache.set("e-1", status)
    assert cache.get("e-1") is status


def test_worker_status_cache_pop_removes_entry() -> None:
    # TS-01-02: pop then get returns None.
    cache = WorkerStatusCache()
    status = _status("e-1")
    cache.set("e-1", status)
    assert cache.pop("e-1") is status  # hands back what it dropped — the eviction reads it
    assert cache.get("e-1") is None


def test_worker_status_cache_pop_missing_is_noop_and_isolated() -> None:
    # TS-01-03: pop of a missing key is a no-op and never disturbs another env's entry.
    cache = WorkerStatusCache()
    a = _status("env-a")
    b = _status("env-b")
    cache.set("env-a", a)
    cache.set("env-b", b)
    assert cache.pop("env-missing") is None  # no error
    cache.pop("env-a")
    assert cache.get("env-a") is None
    assert cache.get("env-b") is b  # untouched
    assert cache.get("env-missing") is None


# --- slice 082: the ONE alive/terminating/failed predicate (CT-04/CT-05/CT-06/CT-10) ----


@pytest.mark.parametrize("phase", ["Pending", "Running"])
@pytest.mark.parametrize("ready", [True, False])
def test_pending_and_running_pods_are_alive_ready_or_not(phase: str, ready: bool) -> None:
    # CT-04: alive = present, not terminating, not failed — Pending and Running both count, ready
    # or not (a pod evicted before it ever went Ready still existed).
    assert pod_liveness(LivePod(phase=phase, ready=ready)) is PodLiveness.alive


def test_absent_pod_is_absent() -> None:
    assert pod_liveness(None) is PodLiveness.absent


def test_a_pod_with_a_deletion_timestamp_is_terminating_not_alive() -> None:
    # CT-05: the terminating exclusion — a dying pod (the old pod of a /stop → /start restart) is
    # never evidence that the env's pod is up.
    pod = LivePod(phase="Running", ready=True, deleting=True)
    assert pod_liveness(pod) is PodLiveness.terminating


def test_a_failed_pod_is_failed_not_alive() -> None:
    # CT-06: the failed exclusion — an evicted corpse is present, but dead.
    assert pod_liveness(LivePod(phase="Failed", ready=False)) is PodLiveness.failed


def test_terminating_wins_over_failed() -> None:
    # A corpse already being reaped classifies as terminating; either way it is NOT alive, which is
    # the property every consumer of the marker depends on.
    pod = LivePod(phase="Failed", ready=False, deleting=True)
    assert pod_liveness(pod) is PodLiveness.terminating


def test_the_predicate_runs_over_the_watch_extraction() -> None:
    # The predicate is taken over a LivePod, so it works identically on a raw k8s object (a model
    # object in production, a dict in FakeCoreV1) once run through live_pod_from_obj.
    obj = {
        "metadata": {"deletion_timestamp": "2026-07-01T12:00:00Z"},
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
    }
    assert pod_liveness(live_pod_from_obj(obj)) is PodLiveness.terminating
    assert pod_liveness(live_pod_from_obj({"status": {"phase": "Failed"}})) is PodLiveness.failed
    assert pod_liveness(live_pod_from_obj({"status": {"phase": "Running"}})) is PodLiveness.alive


# --- the raw-object → PodLiveness seam (slice 082, CT-29): ONE classifier, both shapes ---


def _obj_pod(phase: str = "Running", *, deleting: bool = False) -> SimpleNamespace:
    """A pod as the real ``kubernetes`` client hands it back — attributes, not keys (a ``V1Pod``
    stand-in). The fake serves dicts, so this is the shape no fake-served test can cover."""
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="env-pod", deletion_timestamp="2026-07-01T12:00:00Z" if deleting else None
        ),
        status=SimpleNamespace(phase=phase, reason="Evicted" if phase == "Failed" else None),
        spec=SimpleNamespace(node_name="srvk8s4"),
    )


@pytest.mark.parametrize(
    ("shape", "obj", "expected"),
    [
        ("absent", None, PodLiveness.absent),
        ("dict-running", {"status": {"phase": "Running"}}, PodLiveness.alive),
        ("dict-failed", {"status": {"phase": "Failed"}}, PodLiveness.failed),
        (
            "dict-terminating",
            {"metadata": {"deletion_timestamp": "2026-07-01T12:00:00Z"}},
            PodLiveness.terminating,
        ),
        # No status at all (a pod object the apiserver has not filled in yet, and what the fake's
        # write path stores): phase defaults to Unknown → NOT failed → alive. The safe direction —
        # create_pod leaves such a pod in place rather than deleting a pod it cannot judge.
        ("dict-without-status", {"metadata": {"name": "env-pod"}}, PodLiveness.alive),
        ("model-running", _obj_pod("Running"), PodLiveness.alive),
        ("model-failed", _obj_pod("Failed"), PodLiveness.failed),
        ("model-terminating", _obj_pod("Running", deleting=True), PodLiveness.terminating),
    ],
)
def test_pod_liveness_from_obj_classifies_dicts_and_model_objects_alike(
    shape: str, obj: Any, expected: PodLiveness
) -> None:
    # CT-29: the one raw-object seam — every consumer (the marker's confirming read, the departure
    # detector, create_pod's already-exists branch) classifies through it, so a dict (FakeCoreV1,
    # fixtures) and a model object (production) can never be judged differently.
    assert pod_liveness_from_obj(obj) is expected


def test_pod_liveness_from_obj_is_the_extraction_composed_with_the_predicate() -> None:
    # It is exactly live_pod_from_obj → pod_liveness — no private walk, no second predicate.
    obj = {"status": {"phase": "Failed", "reason": "Evicted"}}
    assert pod_liveness_from_obj(obj) is pod_liveness(live_pod_from_obj(obj))


def test_failed_phases_has_exactly_one_home() -> None:
    # CT-10: status.py resolves "failed" through live.FAILED_PHASES — there is no second phase
    # predicate/constant in the tree (grep-able: the "Failed" literal appears once, in live.py).
    from kubecoder_controller import live, status

    assert status.FAILED_PHASES is FAILED_PHASES
    assert not hasattr(status, "_FAILED_PHASES")

    src = Path(live.__file__).parent
    holders = sorted(
        path.name for path in src.glob("*.py") if '"Failed"' in path.read_text(encoding="utf-8")
    )
    assert holders == ["live.py"]


# --- slice 083: the deployment stamp read back off a running pod (D156) -----------------


def test_deployment_stamp_lifted_from_both_pod_shapes() -> None:
    # CT-05: the stamp is read through the same tolerant walk as the Service's dns annotation, so
    # it works for BOTH shapes the extractor sees — a plain dict (FakeCoreV1) and an attribute-style
    # model object (the V1Pod the k8s client hands back in production). A dict-only walk would pass
    # the whole suite and read nothing in the cluster.
    as_dict = _pod()
    as_dict["metadata"] = {"annotations": {DEPLOYMENT_ID_ANNOTATION: "2026-07-13 09:41:07Z"}}
    assert live_pod_from_obj(as_dict).deployment_id == "2026-07-13 09:41:07Z"

    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations={DEPLOYMENT_ID_ANNOTATION: "2026-07-14 08:00:00Z"}),
        status=SimpleNamespace(phase="Running"),
        spec=SimpleNamespace(node_name="srvk8s4"),
    )
    assert live_pod_from_obj(as_model).deployment_id == "2026-07-14 08:00:00Z"


def test_pod_without_the_stamp_extracts_as_no_stamp() -> None:
    # CT-05: absent annotation ⇒ absent value — never "" and never a synthesized default, so the
    # boot roll can tell "no stamp" (a pre-slice pod) from "another deployment's stamp". A pod with
    # no metadata.annotations at all must not raise.
    assert live_pod_from_obj(_pod()).deployment_id is None  # metadata: {}
    other = _pod()
    other["metadata"] = {"annotations": {"homelab.local/unrelated": "x"}}
    assert live_pod_from_obj(other).deployment_id is None
    assert live_pod_from_obj(SimpleNamespace(metadata=None)).deployment_id is None


def test_the_overflow_lease_is_read_off_the_pod() -> None:
    # Slice 240 (V08): the lease is the pod annotation and nothing else; its value names the timer.
    leased = _pod()
    leased["metadata"] = {"annotations": {OVERFLOW_LEASE_ANNOTATION: "t-nightly"}}
    assert live_pod_from_obj(leased).overflow_lease == "t-nightly"
    assert live_pod_from_obj(_pod()).overflow_lease is None


def test_the_secret_checksums_are_read_off_the_pod_and_kept_out_of_its_repr() -> None:
    # Verbatim, and None on a pod from before there were checksums. A log line that shows a pod
    # shows no checksum. Which references the pod starts with is test_secret_checksums.py's.
    stamped = _pod()
    stamped["metadata"] = {
        "annotations": {SECRET_CHECKSUMS_ANNOTATION: '{"catalog": {"a": "f00"}}'}
    }
    pod = live_pod_from_obj(stamped)
    assert pod.secret_checksums == '{"catalog": {"a": "f00"}}'
    assert "f00" not in repr(pod)
    assert live_pod_from_obj(_pod()).secret_checksums is None


# --- slice 142: the container names the pod's spec declares (#447) ----------------------
#
# What the env card's service list is filtered against, so a name this extraction misses is a
# service the card silently drops.


@pytest.mark.parametrize("init_key", ["initContainers", "init_containers"])
def test_container_names_span_main_and_native_sidecars_in_both_spellings(init_key: str) -> None:
    # Both spellings are load-bearing and pinned for the same reason `capacity` pins them: `_get`
    # walks keys/attributes literally with no case conversion, the dict-shaped fake carries the
    # composer's `initContainers` (podcomposer) and prod reads a `V1PodSpec` model object whose
    # attribute is `init_containers`. A read that saw one spelling would pass this whole suite and,
    # in the cluster, filter every service off every card.
    pod = _pod()
    pod["spec"] = {
        "containers": [{"name": "dev"}],
        init_key: [{"name": "home-seed"}, {"name": "postgres"}],
    }
    assert live_pod_from_obj(pod).container_names == {"dev", "home-seed", "postgres"}


def test_container_names_lifted_from_the_model_object_shape() -> None:
    # The production shape end to end: attribute access, snake_case init list.
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(phase="Running", conditions=[]),
        spec=SimpleNamespace(
            node_name="srvk8s4",
            containers=[SimpleNamespace(name="dev")],
            init_containers=[SimpleNamespace(name="postgres")],
        ),
    )
    assert live_pod_from_obj(as_model).container_names == {"dev", "postgres"}


# --- slice 238: the shared clones the pod overmounts on /work ---------------------------
#
# What a running env's project listing reads each shared repo from, so a mount this extraction
# misses is a shared repo the listing reads off the empty mountpoint instead.


@pytest.mark.parametrize("init_key", ["initContainers", "init_containers"])
def test_shared_repo_mounts_are_the_sharedrepo_volumes_across_every_container(
    init_key: str,
) -> None:
    pod = _pod()
    pod["spec"] = {
        "containers": [
            {
                "name": "dev",
                "volumeMounts": [
                    {"name": "work", "mountPath": "/work"},
                    {"name": "sharedrepo-netide-thing", "mountPath": "/work/libs/thing"},
                ],
            }
        ],
        init_key: [
            {
                "name": "esp-idf",
                "volumeMounts": [
                    {"name": "sharedrepo-netide-thing", "mountPath": "/work/libs/thing"},
                    {"name": "sharedrepo-o-other", "mountPath": "/work/other"},
                ],
            }
        ],
    }
    assert live_pod_from_obj(pod).shared_repo_mounts == {
        ("/work/libs/thing", "netide-thing"),
        ("/work/other", "o-other"),
    }


def test_shared_repo_mounts_lifted_from_the_model_object_shape() -> None:
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(phase="Running", conditions=[]),
        spec=SimpleNamespace(
            node_name="srvk8s4",
            containers=[
                SimpleNamespace(
                    name="dev",
                    volume_mounts=[
                        SimpleNamespace(name="shared-tmp", mount_path="/tmp/shared"),
                        SimpleNamespace(name="sharedrepo-netide-thing", mount_path="/work/x"),
                    ],
                )
            ],
            init_containers=None,
        ),
    )
    assert live_pod_from_obj(as_model).shared_repo_mounts == {("/work/x", "netide-thing")}


def test_shared_repo_mounts_read_back_what_the_composer_mounted() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    url = "https://github.com/netide/Thing.git"
    manifest = Manifest.model_validate(
        {"cwd": "DA", "repos": [{"url": url, "path": "libs/thing", "shared": True}]}
    )
    composed = composer.compose(
        "pvginkel-da-abc123",
        "pvginkel/DA",
        manifest,
        "control-tok",
        "self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    assert live_pod_from_obj(composed.pod).shared_repo_mounts == {
        ("/work/libs/thing", repo_slug(url, config.github.clone_host))
    }


# --- slice 142: the counted crash-loop signal (#531) ------------------------------------
#
# `crash_loop_kind` needs a count that says the pod cannot get up NOW, and the raw k8s count cannot
# it: it is cumulative over the pod's whole life and never resets, so an env's ordinary restart
# history reads identically to a loop. What the extraction counts is restarts taken with no Ready in
# between, which the pod's conditions settle: on a pod that has never been Ready the k8s counter is
# exactly that number, and on one that has been Ready no snapshot can recover it.

_POD_START = "2026-08-10T09:00:00Z"


def _crashed(*, restart_count: int, backing_off: bool = True) -> dict:
    """A container status whose last run ended in a crash — waiting out the back-off, or already up
    again on the next attempt."""
    return {
        "restart_count": restart_count,
        "state": (
            {"waiting": {"reason": "CrashLoopBackOff"}}
            if backing_off
            else {"running": {"started_at": "2026-08-10T09:02:00Z"}}
        ),
        "last_state": {"terminated": {"reason": "Error", "exit_code": 1}},
    }


def test_the_crash_loop_count_is_the_worst_container_not_the_sum() -> None:
    # One container restarting three times is a loop; three containers restarting once each is
    # not, and the summing wire field cannot tell them apart. It keeps summing regardless.
    pod = _pod(
        ready=False,
        ready_since=_POD_START,
        container_statuses=[_crashed(restart_count=2), _crashed(restart_count=3)],
    )
    live = live_pod_from_obj(pod)
    assert live.restart_count == 5
    assert live.crash_loop_restarts == 3
    assert crash_loop_kind(live, None) is CrashLoop.never_ready


def test_the_crash_loop_count_sees_a_looping_native_sidecar() -> None:
    # The reason this signal is new rather than a widened `restart_count`: a service sidecar is a
    # native sidecar (an init container), so its restarts never reach the main-container sum — and
    # an env whose sidecar loops is the same shape, up and never Ready.
    pod = _pod(
        ready=False,
        ready_since=_POD_START,
        container_statuses=[{"restart_count": 0}],
        init_container_statuses=[_crashed(restart_count=4)],
    )
    live = live_pod_from_obj(pod)
    assert live.restart_count == 0  # the wire field is untouched
    assert live.crash_loop_restarts == 4


def test_the_crash_loop_count_holds_through_a_back_off_cycle() -> None:
    # Steadiness is the point, not an incidental: a looping container is only in `CrashLoopBackOff`
    # BETWEEN attempts, so a verdict that read its waiting state would drop for the seconds it runs
    # and flap the env `error`↔`starting` — one loud `environment.error` push per cycle. The count
    # reads the same through all three windows of a cycle.
    windows = [
        _crashed(restart_count=3),  # backing off
        _crashed(restart_count=3, backing_off=False),  # up, mid-attempt
        {  # just died again, not yet counted as restarted
            "restart_count": 3,
            "state": {"terminated": {"reason": "Error", "exit_code": 1}},
            "last_state": {"terminated": {"reason": "Error"}},
        },
    ]
    for window in windows:
        live = live_pod_from_obj(
            _pod(ready=False, ready_since=_POD_START, container_statuses=[window])
        )
        assert live.crash_loop_restarts == 3
        assert crash_loop_kind(live, None) is CrashLoop.never_ready


def test_a_pod_that_has_been_ready_counts_nothing() -> None:
    # A long-lived env recovering from an OOM kill: envs here live for weeks and their memory
    # limits book no requests (D124), so kills across a pod's life are a history, not a pathology.
    # Both pods below are the same incident — up, not Ready, one container just down for the second
    # time in a row — and differ only in the restarts the first recovered from weeks earlier. The
    # cumulative counter put that one over the line on its past alone: a `❌ Error` headline and a
    # loud push for the ~20-35s the next attempt takes, on the incident the other rides out.
    with_a_past = _pod(
        ready=False,
        initialized_since="2026-07-20T08:00:00Z",
        ready_since="2026-08-12T14:00:00Z",
        container_statuses=[_crashed(restart_count=20, backing_off=False)],
    )
    live = live_pod_from_obj(with_a_past)
    assert live.restart_count == 20  # the wire field keeps reporting the history
    assert live.crash_loop_restarts == 0
    assert crash_loop_kind(live, None) is None

    fresh = _pod(
        ready=False, ready_since=_POD_START, container_statuses=[_crashed(restart_count=2)]
    )
    assert crash_loop_kind(live_pod_from_obj(fresh), None) is None


def test_the_conditions_are_what_say_the_pod_has_never_been_ready() -> None:
    # `Ready` cannot turn True before `Initialized` does — a container is not ready before it runs,
    # and it does not run before the regular init containers finish. So a `Ready` transition no
    # younger than `Initialized`'s is one the pod has carried, False, since it came up, and the k8s
    # counter behind it is exactly the restarts taken with no Ready in between. One second younger
    # and the pod has served: the count it took to get there is unrecoverable — k8s keeps only the
    # last run — and this reports nothing rather than guessing.
    never_ready = _pod(
        ready=False, ready_since=_POD_START, container_statuses=[_crashed(restart_count=5)]
    )
    assert live_pod_from_obj(never_ready).crash_loop_restarts == 5
    has_served = _pod(
        ready=False,
        initialized_since=_POD_START,
        ready_since="2026-08-10T09:00:01Z",
        container_statuses=[_crashed(restart_count=5)],
    )
    assert live_pod_from_obj(has_served).crash_loop_restarts == 0


def test_a_never_ready_pod_carries_ready_older_than_initialized() -> None:
    # The ordering every REAL never-Ready pod presents, and the one the test above does not build:
    # `Ready` is published False at the pod's first status write, while `Initialized` turns True
    # only once the last regular init container (`home-seed`) finishes, seconds later — so
    # `ready_at` is the OLDER of the two, not the equal one. A live crash-looping prd pod showed
    # `Ready 13:23:40Z` against `Initialized 13:23:49Z` with 5 restarts; of the pods carrying both
    # conditions, only the ones that have served have `ready > init` — what the gate rejects.
    pod = _pod(
        ready=False,
        ready_since=_POD_START,
        initialized_since="2026-08-10T09:00:09Z",
        container_statuses=[_crashed(restart_count=3)],
    )
    live = live_pod_from_obj(pod)
    assert live.crash_loop_restarts == 3
    assert crash_loop_kind(live, None) is CrashLoop.never_ready


def test_condition_times_without_a_zone_are_read_as_the_utc_k8s_emits() -> None:
    # The two conditions are compared against each other, so one of them reaching the extraction
    # without its `Z` must not raise "can't compare offset-naive and offset-aware datetimes" on the
    # watch thread — it is the same instant, and k8s emits nothing but UTC.
    pod = _pod(
        ready=False,
        initialized_since="2026-08-10T09:00:00Z",
        ready_since="2026-08-10T09:00:00",
        container_statuses=[_crashed(restart_count=3)],
    )
    assert live_pod_from_obj(pod).crash_loop_restarts == 3


def test_a_completed_init_containers_retries_are_not_counted() -> None:
    # `home-seed` is a REGULAR init container, so a failing attempt is retried with its restart
    # count incrementing, and once it succeeds that count stays frozen in the status for the pod's
    # whole life. The dev container behind it is then allowed 5 minutes to reach readiness — a
    # normal bring-up, which must never read `error`.
    pod = _pod(
        ready=False,
        ready_since=_POD_START,
        container_statuses=[
            {"restart_count": 0, "state": {"running": {"started_at": "2026-08-10T09:01:00Z"}}}
        ],
        init_container_statuses=[
            {
                "restart_count": 3,
                "state": {"terminated": {"reason": "Completed", "exit_code": 0}},
                "last_state": {"terminated": {"reason": "Error", "exit_code": 1}},
            }
        ],
    )
    live = live_pod_from_obj(pod)
    assert live.crash_loop_restarts == 0
    assert crash_loop_kind(live, None) is None


def test_the_crash_loop_count_of_a_clean_pod_is_zero() -> None:
    assert live_pod_from_obj(_pod(ready_since=_POD_START)).crash_loop_restarts == 0
    assert live_pod_from_obj({}).crash_loop_restarts == 0


def test_the_crash_loop_count_lifted_from_the_model_object_shape() -> None:
    # The production shape: attribute access over both status lists, and `datetime` objects rather
    # than RFC3339 strings for the two condition times the count compares.
    def _looping(restart_count: int) -> SimpleNamespace:
        return SimpleNamespace(
            restart_count=restart_count,
            state=SimpleNamespace(terminated=None),
            last_state=SimpleNamespace(terminated=SimpleNamespace(reason="Error", exit_code=1)),
        )

    def _condition(condition_type: str, status: str) -> SimpleNamespace:
        return SimpleNamespace(
            type=condition_type,
            status=status,
            reason=None,
            last_transition_time=datetime(2026, 8, 10, 9, 0, tzinfo=UTC),
        )

    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(
            phase="Running",
            reason=None,
            conditions=[_condition("Ready", "False"), _condition("Initialized", "True")],
            container_statuses=[_looping(1)],
            init_container_statuses=[_looping(6)],
        ),
        spec=SimpleNamespace(node_name=None),
    )
    assert live_pod_from_obj(as_model).crash_loop_restarts == 6


# --- slice 184: the per-container restart POSITION (#551) -------------------------------
#
# The count above answers *is this pod looping*, and it can only answer it for a pod that has never
# been Ready. For a pod that HAS served the answer is a delta — where the counters stand now, minus
# where they stood at the last Ready — so what the extraction has to hand out is the raw position,
# per container and including the sidecars. `ready_watermark.py` records one; `crash_loop_kind`
# subtracts it.


def _restarted(name: str, restart_count: int) -> dict:
    return {"name": name, "restart_count": restart_count}


def test_the_restart_position_is_per_container_and_sees_the_sidecars() -> None:
    # The two properties a delta needs and the summing wire field has neither of: it is keyed per
    # container, so three containers restarting once each can never read as one looping three
    # times, and it counts the native sidecars, which contribute nothing to that sum.
    pod = _pod(
        container_statuses=[_restarted("dev", 2), _restarted("postgres", 1)],
        init_container_statuses=[_restarted("minio", 4)],
    )
    live = live_pod_from_obj(pod)
    assert dict(live.container_restarts) == {"dev": 2, "postgres": 1, "minio": 4}
    assert live.restart_count == 3  # the wire field: the main containers, summed


def test_the_restart_position_is_reported_for_a_pod_that_has_served() -> None:
    # THE difference from `crash_loop_restarts`, and the whole reason the field exists: that count
    # is deliberately 0 on a pod that has been Ready, because no snapshot can split the counter at
    # the Ready it lost. The position makes no such judgement — it is where the counting stands,
    # and the watermark is what splits it.
    served = _pod(
        ready=False,
        initialized_since=_POD_START,
        ready_since="2026-08-10T09:00:01Z",
        container_statuses=[_restarted("dev", 20)],
    )
    live = live_pod_from_obj(served)
    assert live.crash_loop_restarts == 0
    assert dict(live.container_restarts) == {"dev": 20}


def test_the_restart_position_keeps_a_completed_init_containers_frozen_count() -> None:
    # `_crash_loop_restarts` skips a cleanly-terminated container by hand, because `home-seed`'s
    # retry count freezes in the status for the pod's whole life. The position needs no such rule:
    # a frozen count stands identically on both sides of a subtraction and cancels itself out.
    pod = _pod(
        container_statuses=[_restarted("dev", 0)],
        init_container_statuses=[
            {
                "name": "home-seed",
                "restart_count": 3,
                "state": {"terminated": {"reason": "Completed", "exit_code": 0}},
            }
        ],
    )
    assert dict(live_pod_from_obj(pod).container_restarts) == {"home-seed": 3, "dev": 0}


def test_the_restart_position_of_a_pod_with_no_container_statuses_is_empty() -> None:
    # A pod k8s has not written statuses for yet — and the degenerate object. Empty, never a guess.
    assert live_pod_from_obj(_pod()).container_restarts == frozenset()
    assert live_pod_from_obj({}).container_restarts == frozenset()


def test_a_container_status_without_a_name_is_dropped_from_the_restart_position() -> None:
    # A position has to be keyed to a container to be subtracted from one. Every real container
    # status carries a name; a nameless entry is dropped rather than collapsed under a stand-in key
    # that a second nameless entry would then overwrite.
    pod = _pod(container_statuses=[{"restart_count": 7}, _restarted("dev", 1)])
    assert dict(live_pod_from_obj(pod).container_restarts) == {"dev": 1}


def test_the_pod_uid_is_lifted_raw_and_never_invented() -> None:
    # The identity a durable fact about a pod is matched against (``ReadyWatermark.pod_uid``): the
    # apiserver's uid for the pod OBJECT, which a same-named replacement never inherits. Raw, like
    # the deployment stamp beside it — an object carrying none reads None rather than a stand-in
    # that two different pods would then share.
    pod = _pod()
    pod["metadata"]["uid"] = "8c1f4d2e-0000-4a11-9b3c-000000000001"
    assert live_pod_from_obj(pod).uid == "8c1f4d2e-0000-4a11-9b3c-000000000001"
    assert live_pod_from_obj(_pod()).uid is None
    assert live_pod_from_obj({}).uid is None


def test_the_restart_position_lifted_from_the_model_object_shape() -> None:
    # The production shape: attribute access over both status lists.
    def _status(name: str, restart_count: int) -> SimpleNamespace:
        return SimpleNamespace(
            name=name,
            restart_count=restart_count,
            state=SimpleNamespace(terminated=None, waiting=None),
            last_state=SimpleNamespace(terminated=None),
            image=None,
        )

    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(
            phase="Running",
            reason=None,
            conditions=[],
            container_statuses=[_status("dev", 2)],
            init_container_statuses=[_status("postgres", 5)],
        ),
        spec=SimpleNamespace(node_name=None),
    )
    assert dict(live_pod_from_obj(as_model).container_restarts) == {"dev": 2, "postgres": 5}


# --- slice 253: each native sidecar's last termination, and the memory limits (KC-216) ---
#
# The tool-restart warning says WHY a tool container stopped, and for an out-of-memory kill which
# limit it hit. Both come off the pod the controller already watches: a sidecar's termination off
# `status.init_container_statuses`, which `_restart_reason` never reads, and the limit off the spec.

_OOM_KILLED = {"reason": "OOMKilled", "exit_code": 137, "finished_at": "2026-11-12T08:15:30Z"}


def _sidecar_pod(init_key: str = "initContainers", policy_key: str = "restartPolicy") -> dict:
    """A pod with a run-to-completion init, two native sidecars and the dev container."""
    pod = _pod(
        container_statuses=[
            {"name": "dev", "restart_count": 1, "last_state": {"terminated": dict(_OOM_KILLED)}}
        ],
        init_container_statuses=[
            {
                "name": "home-seed",
                "restart_count": 0,
                "state": {"terminated": {"reason": "Completed", "exit_code": 0}},
            },
            {
                "name": "esp-idf",
                "restart_count": 1,
                "state": {"running": {}},
                "last_state": {"terminated": dict(_OOM_KILLED)},
            },
            {"name": "postgres", "restart_count": 0, "state": {"running": {}}, "last_state": {}},
        ],
    )
    pod["spec"] = {
        "containers": [{"name": "dev", "resources": {"limits": {"memory": "8Gi"}}}],
        init_key: [
            {"name": "home-seed"},
            {
                "name": "esp-idf",
                policy_key: "Always",
                "resources": {"limits": {"memory": "2Gi"}, "requests": {"memory": "0"}},
            },
            {"name": "postgres", policy_key: "Always", "resources": {"limits": {"cpu": "1"}}},
        ],
    }
    return pod


@pytest.mark.parametrize(
    ("init_key", "policy_key"),
    [("initContainers", "restartPolicy"), ("init_containers", "restart_policy")],
)
def test_a_native_sidecars_last_termination_is_lifted_off_the_pod(
    init_key: str, policy_key: str
) -> None:
    # Exactly the sidecars: `home-seed` is an init container too, but one that runs to completion
    # (no `restartPolicy: Always`), and the dev container's cause stays `restart_reason`. A sidecar
    # that has never terminated is absent rather than carrying an empty record. Both spec spellings
    # are pinned, for the reason `container_names` pins them.
    live = live_pod_from_obj(_sidecar_pod(init_key, policy_key))
    assert dict(live.sidecar_terminations) == {
        "esp-idf": ContainerTermination(
            reason="OOMKilled",
            exit_code=137,
            finished_at=datetime(2026, 11, 12, 8, 15, 30, tzinfo=UTC),
        )
    }
    assert (live.restart_reason, live.restart_exit_code) == ("OOMKilled", 137)


def test_a_sidecar_that_is_down_right_now_reports_the_run_that_just_ended() -> None:
    # Between a kill and the restart the status holds two terminations: the run that just ended
    # (`state.terminated`) and the one before it (`last_state.terminated`). The most recent wins.
    pod = _sidecar_pod()
    pod["status"]["init_container_statuses"][1] = {
        "name": "esp-idf",
        "restart_count": 2,
        "state": {"terminated": {"reason": "Error", "exit_code": 1}},
        "last_state": {"terminated": dict(_OOM_KILLED)},
    }
    assert dict(live_pod_from_obj(pod).sidecar_terminations) == {
        "esp-idf": ContainerTermination(reason="Error", exit_code=1, finished_at=None)
    }


def test_a_termination_is_never_given_a_cause_the_pod_does_not_report() -> None:
    # A `terminated` state with nothing in it is recorded as it stands: every field None, and no
    # token stands in for the reason.
    pod = _sidecar_pod()
    pod["status"]["init_container_statuses"][1]["last_state"] = {"terminated": {}}
    assert dict(live_pod_from_obj(pod).sidecar_terminations) == {
        "esp-idf": ContainerTermination(reason=None, exit_code=None, finished_at=None)
    }
    assert live_pod_from_obj(_pod()).sidecar_terminations == frozenset()
    assert live_pod_from_obj({}).sidecar_terminations == frozenset()


@pytest.mark.parametrize("init_key", ["initContainers", "init_containers"])
def test_the_memory_limit_each_container_declares_is_read_off_the_spec(init_key: str) -> None:
    # Main container and sidecar alike. One declaring no memory limit (`home-seed` declares no
    # resources at all, `postgres` here a cpu limit only) is absent, never defaulted.
    live = live_pod_from_obj(_sidecar_pod(init_key))
    assert dict(live.container_memory_limits) == {"dev": "8Gi", "esp-idf": "2Gi"}
    assert live_pod_from_obj(_pod()).container_memory_limits == frozenset()


def test_sidecar_terminations_and_memory_limits_lifted_from_the_model_object_shape() -> None:
    # The production shape: attribute access, the snake_case init list and `restart_policy`, a
    # `datetime` where the fakes carry a string, and `resources.limits` a plain dict on a model.
    finished_at = datetime(2026, 11, 12, 8, 15, 30, tzinfo=UTC)
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(annotations=None),
        status=SimpleNamespace(
            phase="Running",
            reason=None,
            conditions=[],
            container_statuses=[],
            init_container_statuses=[
                SimpleNamespace(
                    name="esp-idf",
                    restart_count=1,
                    image=None,
                    state=SimpleNamespace(terminated=None, waiting=None),
                    last_state=SimpleNamespace(
                        terminated=SimpleNamespace(
                            reason="OOMKilled", exit_code=137, finished_at=finished_at
                        )
                    ),
                )
            ],
        ),
        spec=SimpleNamespace(
            node_name="srvk8s4",
            containers=[SimpleNamespace(name="dev", resources=SimpleNamespace(limits=None))],
            init_containers=[
                SimpleNamespace(
                    name="esp-idf",
                    restart_policy="Always",
                    resources=SimpleNamespace(limits={"memory": "2Gi"}),
                )
            ],
        ),
    )
    live = live_pod_from_obj(as_model)
    assert dict(live.sidecar_terminations) == {
        "esp-idf": ContainerTermination(reason="OOMKilled", exit_code=137, finished_at=finished_at)
    }
    assert dict(live.container_memory_limits) == {"esp-idf": "2Gi"}


def test_a_composed_tool_sidecar_is_read_back_as_one_with_its_memory_limit() -> None:
    # Against what the composer really writes: a tool and a service are native sidecars there, so a
    # termination the pod reports for either is lifted, and the tool's limit is the catalog's.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    manifest = Manifest.model_validate(
        {"cwd": "DA", "services": ["postgres"], "tools": [{"use": "esp-idf"}]}
    )
    composed = composer.compose(
        "pvginkel-da-abc123",
        "pvginkel/DA",
        manifest,
        "control-tok",
        "self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    pod = composed.pod
    pod["status"] = {
        "phase": "Running",
        "init_container_statuses": [
            {"name": name, "restart_count": 1, "last_state": {"terminated": dict(_OOM_KILLED)}}
            for name in ("home-seed", "esp-idf", "postgres")
        ],
    }
    live = live_pod_from_obj(pod)
    assert {name for name, _termination in live.sidecar_terminations} == {"esp-idf", "postgres"}
    assert dict(live.container_memory_limits)["esp-idf"] == "2Gi"


# --- slice 184: the crash loop of a pod that HAS served (#551) ---------------------------
#
# The count above answers only for a pod that never got up. For one that WAS Ready and is now
# looping DOWN the count is a delta: where the counters stand now, minus where the durable
# last-Ready watermark says they stood when the pod last served. The predicate takes both halves.

_SERVED_UID = "8c1f4d2e-0000-4a11-9b3c-000000000551"


def _looping_down(
    restarts: dict[str, int],
    *,
    sidecars: dict[str, int] | None = None,
    ready: bool = False,
    phase: str = "Running",
    uid: str | None = _SERVED_UID,
) -> LivePod:
    """A pod that HAS served — Ready younger than Initialized — and is now up and not Ready."""
    pod = _pod(
        phase=phase,
        ready=ready,
        initialized_since=_POD_START,
        ready_since="2026-08-10T09:00:01Z",
        container_statuses=[_restarted(name, count) for name, count in restarts.items()],
        init_container_statuses=[
            _restarted(name, count) for name, count in (sidecars or {}).items()
        ],
    )
    pod["metadata"]["uid"] = uid
    return live_pod_from_obj(pod)


def _watermark(restarts: dict[str, int], *, uid: str | None = _SERVED_UID) -> ReadyWatermark:
    return ReadyWatermark(pod_uid=uid, restarts=restarts)


def test_a_pod_that_served_is_looping_when_the_delta_reaches_the_line() -> None:
    # The pod the slice is about, and why it needed durable state at all: its own counter reports
    # NOTHING (the extraction declines a pod that has served), so with no watermark it is the
    # undiagnosed env — and against one it is a loop.
    pod = _looping_down({"dev": 7})
    assert pod.crash_loop_restarts == 0
    assert crash_loop_kind(pod, None) is None
    assert crash_loop_kind(pod, _watermark({"dev": 4})) is CrashLoop.was_ready


def test_the_delta_is_measured_against_the_pod_the_watermark_names() -> None:
    # THE identity gate. Nothing clears the field when a pod is replaced — an op change is not a pod
    # change — so a record left over from the previous pod is the ordinary case, and a replacement's
    # counters start again at zero. Subtracting across that boundary measures one pod's history
    # against another's: below the live position it invents a loop, above it the delta goes negative
    # and reads as "not looping", which would silence that env for as long as the pod lives.
    pod = _looping_down({"dev": 7})
    assert crash_loop_kind(pod, _watermark({"dev": 4}, uid="the-pod-before")) is None
    assert crash_loop_kind(pod, _watermark({"dev": 4})) is CrashLoop.was_ready


def test_the_delta_is_per_container_and_sees_the_sidecars() -> None:
    # The same two properties the never-Ready count has, for the same reasons: three containers
    # restarting once each since the last Ready is not one container looping three times, and a
    # native service sidecar loops the env down exactly like a main container does.
    at_ready = _watermark({"dev": 1, "postgres": 1, "minio": 1})
    spread = _looping_down({"dev": 2, "postgres": 2}, sidecars={"minio": 2})
    assert crash_loop_kind(spread, at_ready) is None
    sidecar_looping = _looping_down({"dev": 1, "postgres": 1}, sidecars={"minio": 4})
    assert crash_loop_kind(sidecar_looping, at_ready) is CrashLoop.was_ready


def test_a_container_the_watermark_does_not_name_counts_from_zero() -> None:
    # Where a counter starts. The watermark names every container the pod ran when it last served —
    # a Ready pod has a status for each — so an unnamed one is a container it did not have then,
    # and all of its restarts were taken since.
    pod = _looping_down({"dev": 0}, sidecars={"minio": 3})
    assert crash_loop_kind(pod, _watermark({"dev": 0})) is CrashLoop.was_ready


def test_a_completed_init_containers_frozen_count_cancels_itself_out() -> None:
    # `_crash_loop_restarts` skips a cleanly-terminated container by hand; the delta needs no such
    # rule. `home-seed`'s retry count freezes in the pod's status for the pod's whole life, so it
    # stands identically on both sides of the subtraction and contributes 0.
    pod = _looping_down({"dev": 1}, sidecars={"home-seed": 3})
    assert crash_loop_kind(pod, _watermark({"dev": 0, "home-seed": 3})) is None


def test_the_was_ready_delta_holds_through_a_back_off_cycle() -> None:
    # Steadiness, on the second half: the verdict must not flap `error`↔`starting` while a looping
    # container sits in `CrashLoopBackOff` between attempts — every flap is a loud
    # `environment.error` push. The position is the same in all three windows of a cycle.
    at_ready = _watermark({"dev": 4})
    windows = [
        {**_crashed(restart_count=7), "name": "dev"},  # backing off
        {**_crashed(restart_count=7, backing_off=False), "name": "dev"},  # up, mid-attempt
        {  # just died again, not yet counted as restarted
            "name": "dev",
            "restart_count": 7,
            "state": {"terminated": {"reason": "Error", "exit_code": 1}},
        },
    ]
    for window in windows:
        pod = _pod(
            ready=False,
            initialized_since=_POD_START,
            ready_since="2026-08-10T09:00:01Z",
            container_statuses=[window],
        )
        pod["metadata"]["uid"] = _SERVED_UID
        assert crash_loop_kind(live_pod_from_obj(pod), at_ready) is CrashLoop.was_ready


def test_the_two_halves_share_the_gates_and_the_never_ready_one_answers_first() -> None:
    # A Ready pod is never looping, whatever the delta says — which is what makes the diagnosis gone
    # on the first read after recovery, before the re-stamp lands. A Pending pod stays the wedge's
    # territory. And a pod that has never been Ready is answered by its own counter, so the halves
    # cannot disagree about it.
    at_ready = _watermark({"dev": 0})
    assert crash_loop_kind(_looping_down({"dev": 7}, ready=True), at_ready) is None
    assert crash_loop_kind(_looping_down({"dev": 7}, phase="Pending"), at_ready) is None
    never_ready = _pod(
        ready=False,
        ready_since=_POD_START,
        container_statuses=[{**_crashed(restart_count=3), "name": "dev"}],
    )
    never_ready["metadata"]["uid"] = _SERVED_UID
    assert crash_loop_kind(live_pod_from_obj(never_ready), at_ready) is CrashLoop.never_ready


# --- the digests the pod was composed at -------------------------------------------------
#
# What the image-drift read compares with each tag's digest now, so a container this extraction
# misses is one whose stale image goes unreported.

_PINNED = "sha256:" + "b" * 64
_DEV_PINNED = "sha256:" + "c" * 64
_LOCAL_PINNED = "sha256:" + "d" * 64
_LOCAL_HOME = "registry:5000/local-home:latest"


def _container_pin(name: str, image: str, digest: str) -> DigestPin:
    return DigestPin(ImageCarrierKind.container, name, image, digest)


def _volume_pin(name: str, image: str, digest: str) -> DigestPin:
    return DigestPin(ImageCarrierKind.image_volume, name, image, digest)


@pytest.mark.parametrize("init_key", ["initContainers", "init_containers"])
def test_pinned_images_join_the_annotation_with_the_spec_digest(init_key: str) -> None:
    pod = _pod()
    pod["metadata"]["annotations"] = {
        CATALOG_IMAGES_ANNOTATION: json.dumps(
            {"dev": "registry:5000/dev:latest", "aac-tools": "registry:5000/aac-tools:latest"}
        )
    }
    pod["spec"] = {
        "containers": [{"name": "dev", "image": f"registry:5000/dev@{_DEV_PINNED}"}],
        init_key: [
            {"name": "aac-tools", "image": f"registry:5000/aac-tools@{_PINNED}"},
            # Composed as written (the fallback): no digest to compare.
            {"name": "postgres", "image": "registry:5000/postgres:16"},
            # Not named by the annotation (an inline tool, an upstream image).
            {"name": "kaniko", "image": f"upstream.example/kaniko@{_PINNED}"},
        ],
    }
    assert live_pod_from_obj(pod).pinned_images == {
        _container_pin("dev", "registry:5000/dev:latest", _DEV_PINNED),
        _container_pin("aac-tools", "registry:5000/aac-tools:latest", _PINNED),
    }


@pytest.mark.parametrize("annotation", [None, "{not json"])
def test_a_pod_without_a_readable_annotation_pins_nothing(annotation: str | None) -> None:
    pod = _pod()
    if annotation is not None:
        pod["metadata"]["annotations"] = {CATALOG_IMAGES_ANNOTATION: annotation}
    pod["spec"] = {"containers": [{"name": "dev", "image": f"registry:5000/dev@{_PINNED}"}]}
    assert live_pod_from_obj(pod).pinned_images == frozenset()


def test_pinned_images_lifted_from_the_model_object_shape() -> None:
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(
            annotations={CATALOG_IMAGES_ANNOTATION: json.dumps({"go": "registry:5000/go:latest"})}
        ),
        status=SimpleNamespace(phase="Running", conditions=[]),
        spec=SimpleNamespace(
            node_name="srvk8s4",
            containers=[SimpleNamespace(name="dev", image="registry:5000/dev:latest")],
            init_containers=[SimpleNamespace(name="go", image=f"registry:5000/go@{_PINNED}")],
        ),
    )
    assert live_pod_from_obj(as_model).pinned_images == {
        _container_pin("go", "registry:5000/go:latest", _PINNED)
    }


def test_pinned_images_read_back_what_the_composer_pinned() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    dev = "registry:5000/kube-coder-dev:latest"
    composed = composer.compose(
        "pvginkel-da-abc123",
        "pvginkel/DA",
        Manifest.model_validate({"cwd": "DA"}),
        "control-tok",
        "self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
        images={dev: PinnedImage(f"registry:5000/kube-coder-dev@{_PINNED}")},
    )
    # The dev container and the two inits that run its image are all reported.
    assert live_pod_from_obj(composed.pod).pinned_images == {
        _container_pin("dev", dev, _PINNED),
        _container_pin("policy-render", dev, _PINNED),
        _container_pin("home-seed", dev, _PINNED),
    }


# Slice 253: the local-home ImageVolume's pin, recorded beside the containers'.


def _pod_with_pinned_volume(volume_annotation: str | None) -> dict[str, Any]:
    """A pod whose dev container and ``home-local`` image volume both carry a digest, annotated
    for the container and — unless ``volume_annotation`` is None — for the volume."""
    pod = _pod()
    annotations = {CATALOG_IMAGES_ANNOTATION: json.dumps({"dev": "registry:5000/dev:latest"})}
    if volume_annotation is not None:
        annotations[CATALOG_IMAGE_VOLUMES_ANNOTATION] = volume_annotation
    pod["metadata"]["annotations"] = annotations
    pod["spec"] = {
        "containers": [{"name": "dev", "image": f"registry:5000/dev@{_DEV_PINNED}"}],
        "volumes": [
            {
                "name": "home-local",
                "image": {"reference": f"registry:5000/local-home@{_LOCAL_PINNED}"},
            },
            # An image volume the annotation does not name: an app pin, composed as written.
            {"name": "worker", "image": {"reference": f"registry:5000/worker@{_PINNED}"}},
            {"name": "work", "hostPath": {"path": "/zfs/work"}},
        ],
    }
    return pod


_DEV_PIN = DigestPin(ImageCarrierKind.container, "dev", "registry:5000/dev:latest", _DEV_PINNED)


def test_pinned_images_carry_an_image_volume_the_annotation_names() -> None:
    pod = _pod_with_pinned_volume(json.dumps({"home-local": _LOCAL_HOME}))
    assert live_pod_from_obj(pod).pinned_images == {
        _DEV_PIN,
        _volume_pin("home-local", _LOCAL_HOME, _LOCAL_PINNED),
    }


def test_an_image_volume_composed_as_written_pins_nothing() -> None:
    pod = _pod_with_pinned_volume(json.dumps({"home-local": _LOCAL_HOME}))
    pod["spec"]["volumes"][0]["image"] = {"reference": _LOCAL_HOME, "pullPolicy": "Always"}
    assert live_pod_from_obj(pod).pinned_images == {_DEV_PIN}


@pytest.mark.parametrize(
    "volume_annotation",
    [None, "{not json", '["home-local"]', '{"home-local": 7}'],
    ids=["composed before the volume was recorded", "not json", "not an object", "not a string"],
)
def test_a_pod_without_a_readable_volume_record_still_reports_its_containers(
    volume_annotation: str | None,
) -> None:
    # The volume goes unreported until the pod is recomposed; the read never fails.
    pod = _pod_with_pinned_volume(volume_annotation)
    assert live_pod_from_obj(pod).pinned_images == {_DEV_PIN}


def test_a_pinned_image_volume_lifted_from_the_model_object_shape() -> None:
    as_model = SimpleNamespace(
        metadata=SimpleNamespace(
            annotations={CATALOG_IMAGE_VOLUMES_ANNOTATION: json.dumps({"home-local": _LOCAL_HOME})}
        ),
        status=SimpleNamespace(phase="Running", conditions=[]),
        spec=SimpleNamespace(
            node_name="srvk8s4",
            containers=[SimpleNamespace(name="dev", image="registry:5000/dev:latest")],
            init_containers=[],
            volumes=[
                SimpleNamespace(
                    name="home-local",
                    image=SimpleNamespace(reference=f"registry:5000/local-home@{_LOCAL_PINNED}"),
                ),
                SimpleNamespace(name="work", image=None),
            ],
        ),
    )
    assert live_pod_from_obj(as_model).pinned_images == {
        _volume_pin("home-local", _LOCAL_HOME, _LOCAL_PINNED)
    }


def test_pinned_images_read_back_the_local_home_volume_the_composer_pinned() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    local_home = SAMPLE_CONFIG["images"]["localHome"]
    repository = local_home.rsplit(":", 1)[0]
    composed = composer.compose(
        "pvginkel-da-abc123",
        "pvginkel/DA",
        Manifest.model_validate({"cwd": "DA"}),
        "control-tok",
        "self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
        images={local_home: PinnedImage(f"{repository}@{_LOCAL_PINNED}")},
    )
    assert live_pod_from_obj(composed.pod).pinned_images == {
        _volume_pin("home-local", local_home, _LOCAL_PINNED)
    }
