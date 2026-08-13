from __future__ import annotations

import asyncio
import base64
import logging
from types import SimpleNamespace

import httpx
import pytest

from kubecoder_contracts import TunnelState, TunnelStatus
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import (
    ENV_NOT_READY_DETAIL,
    ENV_NOT_READY_TITLE,
    ENV_REQUEST_FAILED_DETAIL,
    ENV_UNREACHABLE_DETAIL,
    ENV_UNREACHABLE_TITLE,
    ProblemException,
)
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.tunnel import TunnelService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import FakeCoreV1, UnreadableSecretCoreV1, make_store, write_env

ENV_ID = "pvginkel-da-abc123"
TOKEN = "control-token-xyz"


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    """The exception ``raise_for_status`` itself raises, so its message is httpx's real text — the
    worker URL plus the MDN status link. The tunnel's mapping tests face the genuine article for
    the same reason the session/project ones do: that text must never reach the operator."""
    request = httpx.Request("POST", "http://10.0.0.7:44555/capabilities/code-tunnel/start")
    response = httpx.Response(status, request=request)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        response.raise_for_status()
    return exc.value


class FakeWorker:
    def __init__(
        self,
        result: TunnelStatus | None = None,
        *,
        unreachable: bool = False,
        http_status: int | None = None,
    ) -> None:
        self.result = result or TunnelStatus(state=TunnelState.active, url="https://t/x")
        self.unreachable = unreachable
        self.http_status = http_status
        self.calls: list[tuple[str, str, str]] = []

    async def start_tunnel(self, pod_ip: str, token: str) -> TunnelStatus:
        return self._do("start", pod_ip, token)

    async def get_tunnel(self, pod_ip: str, token: str) -> TunnelStatus:
        return self._do("get", pod_ip, token)

    async def stop_tunnel(self, pod_ip: str, token: str) -> None:
        self._do("stop", pod_ip, token)

    def _do(self, op: str, pod_ip: str, token: str) -> TunnelStatus:
        self.calls.append((op, pod_ip, token))
        if self.unreachable:
            raise WorkerUnreachable("connection refused")
        if self.http_status is not None:
            raise _http_status_error(self.http_status)
        return self.result


def _service(
    config: ControllerConfig,
    settings: Settings,
    meta: MetadataStore,
    worker: FakeWorker,
    *,
    running: bool = True,
    with_secret: bool = True,
    pod_ip: str | None = "10.0.0.7",
    core: FakeCoreV1 | None = None,
) -> TunnelService:
    cache = LiveCache()
    core = core or FakeCoreV1()
    write_env(meta, ENV_ID, "pvginkel/DA", op=EnvOp.create)
    if running:
        cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip))
    if with_secret:
        core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(TOKEN.encode()).decode()}
        )
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    return TunnelService(store, cache, K8sClient("kubecoder-prd", core, None), worker)


def test_start_proxies_to_worker_with_pod_ip_and_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    status = asyncio.run(svc.start(ENV_ID))

    assert status.state == TunnelState.active
    assert worker.calls == [("start", "10.0.0.7", TOKEN)]


def test_status_and_stop_proxy(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)
    asyncio.run(svc.status(ENV_ID))
    asyncio.run(svc.stop(ENV_ID))
    assert [c[0] for c in worker.calls] == ["get", "stop"]


def test_tunnel_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 409


def test_tunnel_404_when_unknown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker())
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_tunnel_502_when_no_pod_ip(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pre-flight guard refuses in the shared not-ready copy — the internal wait state it
    fired on is a diagnostic and goes to the log instead."""
    svc = _service(config, settings, metadata_store, FakeWorker(), pod_ip=None)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.tunnel"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.start(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.title == ENV_NOT_READY_TITLE
    assert problem.detail == ENV_NOT_READY_DETAIL
    assert "no pod IP yet" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_tunnel_502_when_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"


# --- worker-op error mapping: operator-facing copy only (slice 085 §4c) ------------------


def test_worker_unreachable_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The tunnel proxy has only the transport mapping, and it follows the same posture: the
    problem carries operator copy only, the raw transport message goes to the log."""
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.tunnel"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.start(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.type == "worker-unreachable"
    assert problem.title == ENV_UNREACHABLE_TITLE
    assert problem.detail == ENV_UNREACHABLE_DETAIL
    assert "connection refused" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_unreachable_log_distinguishes_the_three_tunnel_ops(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """start / status / stop all funnel through the one ``_unreachable`` helper, and a transport
    error's message names neither the env nor the operation — so the helper tags both, and the
    three ops do not collapse into one indistinguishable line."""
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.tunnel"):
        for call in (svc.start, svc.status, svc.stop):
            with pytest.raises(ProblemException):
                asyncio.run(call(ENV_ID))

    lines = [r.getMessage() for r in caplog.records if r.name == "kubecoder_controller.tunnel"]
    assert len(set(lines)) == 3  # each op is distinguishable in the log
    for op, line in zip(("start", "status", "stop"), lines, strict=True):
        assert op in line
        assert f"env={ENV_ID}" in line


# --- worker-origin status mapping: the tunnel's own map (slice 064) ----------------------


def test_worker_409_maps_to_capability_unavailable_on_all_three_ops(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """A tunnel-disabled env answers every tunnel route with a worker 409
    ``capability-unavailable`` — mapped to the controller's own 409 with that slug intact, NOT to
    the gate's env-not-running ``conflict`` and NOT escaping as a raw ``HTTPStatusError``."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=409))

    for call in (svc.start, svc.status, svc.stop):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(call(ENV_ID))
        assert exc.value.problem.status == 409
        assert exc.value.problem.type == "capability-unavailable"
        assert exc.value.problem.title == "code-tunnel is not enabled for this environment"


def test_worker_500_maps_to_internal(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """Anything the tunnel's map does not name → 500 internal, still the controller's own
    problem+json rather than an uncaught exception."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))

    assert exc.value.problem.status == 500
    assert exc.value.problem.type == "internal"


def test_worker_origin_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same posture as the session and project proxies: the httpx repr (worker URL + MDN link)
    never reaches the operator, and the raw text lands in the pod log instead — tagged with the env
    and the op, since all three ops funnel through the one helper."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.tunnel"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.stop(ENV_ID))

    problem = exc.value.problem
    assert problem.title == "the code-tunnel request failed inside the environment"
    assert problem.detail == ENV_REQUEST_FAILED_DETAIL  # curated prose, not the worker's text
    body = problem.model_dump_json()
    assert "http://" not in body
    assert "developer.mozilla.org" not in body
    assert "http://10.0.0.7:44555/capabilities/code-tunnel/start" in caplog.text
    assert f"env={ENV_ID}" in caplog.text
    assert "stop" in caplog.text


def test_curated_worker_409_logs_below_warning(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A capability-unavailable env is an ordinary outcome with curated operator copy — its raw
    text is recorded at ``debug``, not as a warning."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=409))

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.tunnel"):
        with pytest.raises(ProblemException):
            asyncio.run(svc.status(ENV_ID))

    levels = [r.levelno for r in caplog.records if r.name == "kubecoder_controller.tunnel"]
    assert levels == [logging.DEBUG]
    assert f"env={ENV_ID}" in caplog.text


# --- the control token comes from the one fail-closed reader (slice 064) -----------------


def test_tunnel_502_when_control_token_absent(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A running env whose control Secret carries no token: 502 ``worker-unreachable``, and the
    worker is never dialled (there is no token to present).

    Its copy is the *same* as the no-pod-IP guard's — both mean an env that cannot take the
    request yet, and the operator's route out of either is identical — so only the log tells
    them apart."""
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, with_secret=False)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.tunnel"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.start(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.type == "worker-unreachable"
    assert problem.title == ENV_NOT_READY_TITLE
    assert problem.detail == ENV_NOT_READY_DETAIL
    assert "no control token" in caplog.text
    assert f"env={ENV_ID}" in caplog.text
    assert worker.calls == []


def test_tunnel_502_when_control_secret_unreadable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """The Secret READ failing (non-404) is the same refusal, not a 500 —
    ``auth.read_control_token`` is fail-closed and an unreadable control token is exactly what
    502 ``worker-unreachable`` covers."""
    core = UnreadableSecretCoreV1()
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, core=core)

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))

    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"
    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted, then failed closed
    assert worker.calls == []
