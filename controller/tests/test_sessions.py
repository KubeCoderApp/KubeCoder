from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from kubecoder_contracts import (
    SessionCwdsResponse,
    SessionListResponse,
    SessionMode,
    SessionOpResult,
    SessionState,
    SessionView,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.sessions import SessionService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import FakeCoreV1, make_store, write_env

ENV_ID = "pvginkel-da-abc123"
TOKEN = "control-token-xyz"


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://10.0.0.7:44555/sessions")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("worker error", request=request, response=response)


class FakeWorker:
    def __init__(
        self,
        *,
        unreachable: bool = False,
        http_status: int | None = None,
    ) -> None:
        self.unreachable = unreachable
        self.http_status = http_status
        self.calls: list[tuple[str, str, str, str | None]] = []
        self.start_cwds: list[str | None] = []

    async def list_sessions(self, pod_ip: str, token: str) -> SessionListResponse:
        self._do("list", pod_ip, token, None)
        return SessionListResponse(
            sessions=[
                SessionView(
                    name="claude",
                    state=SessionState.running,
                    mode=SessionMode.interactive,
                    cwd="DA",
                    last_activity_at=datetime(2026, 6, 16, 18, 40, 11),
                )
            ]
        )

    async def list_cwds(self, pod_ip: str, token: str) -> SessionCwdsResponse:
        self._do("cwds", pod_ip, token, None)
        return SessionCwdsResponse(cwds=["DA", "DA/packages", "Other"])

    async def start_session(
        self, pod_ip: str, token: str, cwd: str | None = None
    ) -> SessionOpResult:
        self.start_cwds.append(cwd)
        self._do("start", pod_ip, token, None)
        return SessionOpResult(name="claude-2", state=SessionState.running, session_id="8c1f")

    async def stop_session(self, pod_ip: str, token: str, name: str) -> None:
        self._do("stop", pod_ip, token, name)

    async def clear_session(self, pod_ip: str, token: str, name: str) -> SessionOpResult:
        self._do("clear", pod_ip, token, name)
        return SessionOpResult(name=name, state=SessionState.running, session_id="9d2a")

    def _do(self, op: str, pod_ip: str, token: str, name: str | None) -> None:
        self.calls.append((op, pod_ip, token, name))
        if self.unreachable:
            raise WorkerUnreachable("connection refused")
        if self.http_status is not None:
            raise _http_status_error(self.http_status)


def _service(
    config: ControllerConfig,
    settings: Settings,
    meta: MetadataStore,
    worker: FakeWorker,
    *,
    running: bool = True,
    with_secret: bool = True,
    pod_ip: str | None = "10.0.0.7",
) -> SessionService:
    cache = LiveCache()
    core = FakeCoreV1()
    write_env(meta, ENV_ID, "pvginkel/DA", op=EnvOp.create)
    if running:
        cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip))
    if with_secret:
        core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(TOKEN.encode()).decode()}
        )
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    return SessionService(store, cache, K8sClient("kubecoder-prd", core, None), worker)


def test_list_proxies_to_worker_with_pod_ip_and_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.list(ENV_ID))

    assert [s.name for s in result.sessions] == ["claude"]
    assert worker.calls == [("list", "10.0.0.7", TOKEN, None)]


def test_start_proxies_to_worker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.start(ENV_ID))

    assert result.name == "claude-2"
    assert worker.calls == [("start", "10.0.0.7", TOKEN, None)]


def test_list_cwds_proxies_to_worker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.list_cwds(ENV_ID))

    assert result.cwds == ["DA", "DA/packages", "Other"]
    assert worker.calls == [("cwds", "10.0.0.7", TOKEN, None)]


def test_start_forwards_chosen_cwd(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.start(ENV_ID, "DA/packages"))

    assert worker.start_cwds == ["DA/packages"]
    assert worker.calls == [("start", "10.0.0.7", TOKEN, None)]


def test_start_without_cwd_carries_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.start(ENV_ID))

    assert worker.start_cwds == [None]
    assert worker.calls == [("start", "10.0.0.7", TOKEN, None)]


def test_stop_and_clear_proxy_with_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.stop(ENV_ID, "claude-2"))
    result = asyncio.run(svc.clear(ENV_ID, "claude"))

    assert result.name == "claude"
    assert worker.calls == [
        ("stop", "10.0.0.7", TOKEN, "claude-2"),
        ("clear", "10.0.0.7", TOKEN, "claude"),
    ]


def test_sessions_404_when_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker())
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_sessions_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list(ENV_ID))
    assert exc.value.problem.status == 409


def test_sessions_502_when_no_pod_ip(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), pod_ip=None)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list(ENV_ID))
    assert exc.value.problem.status == 502


def test_sessions_502_when_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"


def test_cwds_404_when_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker())
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list_cwds("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_cwds_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list_cwds(ENV_ID))
    assert exc.value.problem.status == 409


def test_cwds_502_when_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list_cwds(ENV_ID))
    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"


def test_clear_unknown_session_passes_through_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=404))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.clear(ENV_ID, "ghost"))
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


def test_start_launch_failed_passes_through_500(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 500
    assert exc.value.problem.type == "internal"
