"""Involuntary-restart reason extraction (slice 007, CT-07).

``live_pod_from_obj`` reads the restart reason + exit code from a pod's container statuses
(snake_case k8s-client keys) and the pod-level ``Evicted`` reason. A clean pod (clean exit
or no termination) carries no reason.
"""

from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_controller.live import live_pod_from_obj


def _pod(
    *,
    phase: str = "Running",
    ready: bool = True,
    container_statuses: list[dict] | None = None,
    reason: str | None = None,
) -> dict:
    status: dict = {
        "phase": phase,
        "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        "container_statuses": container_statuses or [],
    }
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
