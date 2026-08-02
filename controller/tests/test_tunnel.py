from __future__ import annotations

import asyncio
import base64
import logging
from types import SimpleNamespace

import pytest

from kubecoder_contracts import TunnelState, TunnelStatus
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.tunnel import TunnelService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import FakeCoreV1, UnreadableSecretCoreV1, make_store, write_env

ENV_ID = "pvginkel-da-abc123"
TOKEN = "control-token-xyz"


class FakeWorker:
    def __init__(self, result: TunnelStatus | None = None, *, unreachable: bool = False) -> None:
        self.result = result or TunnelStatus(state=TunnelState.active, url="https://t/x")
        self.unreachable = unreachable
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
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), pod_ip=None)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 502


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
    assert problem.title == "worker is unreachable"
    assert problem.detail is None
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


# --- the control token comes from the one fail-closed reader (slice 064) -----------------


def test_tunnel_502_when_control_token_absent(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """A running env whose control Secret carries no token: 502 ``worker-unreachable``, and the
    worker is never dialled (there is no token to present)."""
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, with_secret=False)

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))

    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"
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
