"""Involuntary-restart reason extraction (slice 007, CT-07).

``live_pod_from_obj`` reads the restart reason + exit code from a pod's container statuses
(snake_case k8s-client keys) and the pod-level ``Evicted`` reason. A clean pod (clean exit
or no termination) carries no reason.
"""

from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_contracts import ClaudeCodeStatus, TunnelState, TunnelStatus, WorkerStatus
from kubecoder_controller.live import WorkerStatusCache, live_pod_from_obj


def _status(env_id: str, *, session_state: str = "running") -> WorkerStatus:
    return WorkerStatus(
        env_id=env_id,
        phase="ready",
        claude_code=ClaudeCodeStatus(enabled=True, session_state=session_state),
        code_tunnel=TunnelStatus(state=TunnelState.inactive),
    )


def _pod(
    *,
    phase: str = "Running",
    ready: bool = True,
    container_statuses: list[dict] | None = None,
    init_container_statuses: list[dict] | None = None,
    reason: str | None = None,
) -> dict:
    status: dict = {
        "phase": phase,
        "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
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
        container_statuses=[
            {"restart_count": 2, "last_state": {"terminated": {"reason": "Error"}}}
        ]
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


def test_ready_pod_carries_no_waiting_reason() -> None:
    # TS-04-05: a ready/running pod with no waiting container has no waiting source.
    live = live_pod_from_obj(_pod())
    assert live.waiting_reason is None
    assert live.waiting_image is None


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
    cache.set("e-1", _status("e-1"))
    cache.pop("e-1")
    assert cache.get("e-1") is None


def test_worker_status_cache_pop_missing_is_noop_and_isolated() -> None:
    # TS-01-03: pop of a missing key is a no-op and never disturbs another env's entry.
    cache = WorkerStatusCache()
    a = _status("env-a")
    b = _status("env-b")
    cache.set("env-a", a)
    cache.set("env-b", b)
    cache.pop("env-missing")  # no error
    cache.pop("env-a")
    assert cache.get("env-a") is None
    assert cache.get("env-b") is b  # untouched
    assert cache.get("env-missing") is None
