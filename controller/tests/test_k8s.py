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

from kubecoder_controller.k8s import POD_DELETE_WAIT_SECONDS, K8sClient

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

    K8sClient("ns", Core(), sleep=lambda _s: None).create_pod(POD)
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

    result = K8sClient("ns", Core(), sleep=lambda _s: None).create_pod(POD)
    assert result is None  # create_pod returns nothing on success after the poll loop
    assert state["creates"] == 2  # initial 409 then a successful recreate
    assert state["reads"] == 2  # polled until the pod was gone
    assert state["recreate_body"] is POD  # the recreate reused the original pod body
    assert "env-pod" in pods  # the fake actually holds the recreated pod


def test_create_pod_reraises_plain_already_exists() -> None:
    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            raise _api_exception(409, body='pods "env-pod" already exists')  # not being deleted

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            raise AssertionError("a plain 409 must not poll")

    with pytest.raises(Exception) as exc:
        K8sClient("ns", Core(), sleep=lambda _s: None).create_pod(POD)
    assert exc.value.status == 409


def test_create_pod_reraises_non_409() -> None:
    class Core:
        def create_namespaced_pod(self, _ns: str, body: Any) -> Any:
            raise _api_exception(500, body="boom")

        def read_namespaced_pod(self, name: str, _ns: str) -> Any:
            raise AssertionError("a non-409 must not poll")

    with pytest.raises(Exception) as exc:
        K8sClient("ns", Core(), sleep=lambda _s: None).create_pod(POD)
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

    client = K8sClient("ns", Core(), clock=lambda: next(clock), sleep=lambda _s: None)
    with pytest.raises(Exception) as exc:
        client.create_pod(POD)
    assert exc.value.status == 409
    assert "being deleted" in (exc.value.body or "")
