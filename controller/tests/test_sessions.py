from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from kubecoder_contracts import (
    HeadlessCreateRequest,
    HeadlessSendRequest,
    HeadlessStatus,
    SessionCwdsResponse,
    SessionListResponse,
    SessionLogResponse,
    SessionMode,
    SessionOpResult,
    SessionStartRequest,
    SessionState,
    SessionView,
    StatusSnapshot,
)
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
from kubecoder_controller.sessions import (
    ResponseFormat,
    ResponseStreamSource,
    SessionService,
    open_response_stream,
)
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import FakeCoreV1, UnreadableSecretCoreV1, make_store, write_env

ENV_ID = "pvginkel-da-abc123"
TOKEN = "control-token-xyz"


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    """The exception ``raise_for_status`` itself raises, so its message is httpx's real text —
    the worker URL plus the MDN status link. That is the text slice 085 §4 saw leak onto the
    operator-facing problem ``detail``, so the mapping tests must face the genuine article."""
    request = httpx.Request("POST", "http://10.0.0.7:44555/sessions")
    response = httpx.Response(status, request=request)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        response.raise_for_status()
    return exc.value


SNAP_TIME = datetime(2026, 6, 16, 18, 40, 11)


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
        self.start_requests: list[SessionStartRequest | None] = []
        self.create_requests: list[HeadlessCreateRequest | None] = []
        self.send_requests: list[HeadlessSendRequest] = []
        self.log_args: list[tuple[int | None, int | None]] = []
        self.status_wait_ms: list[int | None] = []

    async def list_sessions(self, pod_ip: str, token: str) -> SessionListResponse:
        self._do("list", pod_ip, token, None)
        return SessionListResponse(
            sessions=[
                SessionView(
                    name="claude",
                    title="Reviewing the deploy chart",
                    state=SessionState.running,
                    mode=SessionMode.interactive,
                    cwd="DA",
                    last_activity_at=datetime(2026, 6, 16, 18, 40, 11),
                    working=False,
                )
            ]
        )

    async def list_cwds(self, pod_ip: str, token: str) -> SessionCwdsResponse:
        self._do("cwds", pod_ip, token, None)
        return SessionCwdsResponse(cwds=["DA", "DA/packages", "Other"], configured_cwd="DA")

    async def start_session(
        self, pod_ip: str, token: str, request: SessionStartRequest | None = None
    ) -> SessionOpResult:
        self.start_requests.append(request)
        self._do("start", pod_ip, token, None)
        return SessionOpResult(name="claude-2", state=SessionState.running, session_id="8c1f")

    async def stop_session(self, pod_ip: str, token: str, name: str) -> None:
        self._do("stop", pod_ip, token, name)

    async def create_headless(
        self, pod_ip: str, token: str, request: HeadlessCreateRequest | None
    ) -> StatusSnapshot:
        self.create_requests.append(request)
        self._do("create_headless", pod_ip, token, None)
        return StatusSnapshot(
            name="claude",
            title="Reviewing the deploy chart",
            mode=SessionMode.headless,
            cwd="DA",
            last_activity_at=SNAP_TIME,
            status=HeadlessStatus.idle,
        )

    async def send_headless(
        self, pod_ip: str, token: str, name: str, request: HeadlessSendRequest
    ) -> None:
        self.send_requests.append(request)
        self._do("send", pod_ip, token, name)

    async def get_session_log(
        self, pod_ip: str, token: str, name: str, head: int | None, tail: int | None
    ) -> SessionLogResponse:
        self.log_args.append((head, tail))
        self._do("log", pod_ip, token, name)
        return SessionLogResponse(lines=["[00:01] started", "[00:02] done"])

    async def interrupt_headless(self, pod_ip: str, token: str, name: str) -> None:
        self._do("interrupt", pod_ip, token, name)

    async def get_session_status(
        self, pod_ip: str, token: str, name: str, wait_ms: int | None
    ) -> StatusSnapshot:
        self.status_wait_ms.append(wait_ms)
        self._do("status", pod_ip, token, name)
        return StatusSnapshot(
            name=name,
            title="Reviewing the deploy chart",
            mode=SessionMode.headless,
            cwd="DA",
            last_activity_at=SNAP_TIME,
            status=HeadlessStatus.busy,
            turn=3,
        )

    def _do(self, op: str, pod_ip: str, token: str, name: str | None) -> None:
        self.calls.append((op, pod_ip, token, name))
        if self.unreachable:
            raise WorkerUnreachable("connection refused")
        if self.http_status is not None:
            raise _http_status_error(self.http_status)


def _no_stream(*_args: object, **_kwargs: object) -> object:
    # The default response-stream source for the buffered-op tests: they never stream, so opening
    # a stream is a bug (it would mean a non-response op reached the streaming leg).
    raise AssertionError("response stream should not be opened in this test")


def _service(
    config: ControllerConfig,
    settings: Settings,
    meta: MetadataStore,
    worker: FakeWorker,
    *,
    running: bool = True,
    with_secret: bool = True,
    pod_ip: str | None = "10.0.0.7",
    response_stream: ResponseStreamSource | None = None,
    core: FakeCoreV1 | None = None,
) -> SessionService:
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
    return SessionService(
        store,
        cache,
        K8sClient("kubecoder-prd", core, None),
        worker,
        response_stream or _no_stream,  # type: ignore[arg-type]
    )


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
    assert result.configured_cwd == "DA"  # the configured folder proxies through unchanged
    assert worker.calls == [("cwds", "10.0.0.7", TOKEN, None)]


def test_start_forwards_the_body_to_the_worker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The controller is a proxy on this route: the chosen cwd AND the first instruction ride to the
    # worker untouched, together or alone.
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.start(ENV_ID, SessionStartRequest(cwd="DA/packages")))
    asyncio.run(svc.start(ENV_ID, SessionStartRequest(initial_prompt="Run the tests.")))
    asyncio.run(svc.start(ENV_ID, SessionStartRequest(cwd="DA", initial_prompt="Run the tests.")))

    assert worker.start_requests == [
        SessionStartRequest(cwd="DA/packages"),
        SessionStartRequest(initial_prompt="Run the tests."),
        SessionStartRequest(cwd="DA", initial_prompt="Run the tests."),
    ]
    assert worker.calls == [("start", "10.0.0.7", TOKEN, None)] * 3


def test_start_without_a_body_carries_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.start(ENV_ID))

    assert worker.start_requests == [None]
    assert worker.calls == [("start", "10.0.0.7", TOKEN, None)]


def test_stop_proxies_with_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.stop(ENV_ID, "claude-2"))

    assert worker.calls == [("stop", "10.0.0.7", TOKEN, "claude-2")]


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
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pre-flight guard refuses in the shared not-ready copy — the internal wait state it
    fired on is a diagnostic and goes to the log instead."""
    svc = _service(config, settings, metadata_store, FakeWorker(), pod_ip=None)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.list(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.title == ENV_NOT_READY_TITLE
    assert problem.detail == ENV_NOT_READY_DETAIL
    assert "no pod IP yet" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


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


def test_start_launch_failed_passes_through_500(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.start(ENV_ID))
    assert exc.value.problem.status == 500
    assert exc.value.problem.type == "internal"


# --- headless drive (slice 075) — the buffered ops -------------------------------------


def test_create_headless_forwards_request_and_returns_snapshot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)
    request = HeadlessCreateRequest(cwd="DA/pkg", agent="code-writer", model="sonnet")

    snap = asyncio.run(svc.create_headless(ENV_ID, request))

    assert snap.mode == SessionMode.headless
    assert snap.status == HeadlessStatus.idle
    assert worker.create_requests == [request]
    assert worker.calls == [("create_headless", "10.0.0.7", TOKEN, None)]


def test_create_headless_without_body_carries_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.create_headless(ENV_ID, None))

    assert worker.create_requests == [None]


def test_send_forwards_message_and_returns_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.send(ENV_ID, "claude", HeadlessSendRequest(message="do the thing")))

    assert result is None
    assert worker.send_requests == [HeadlessSendRequest(message="do the thing")]
    assert worker.calls == [("send", "10.0.0.7", TOKEN, "claude")]


def test_send_busy_session_passes_through_409_session_busy(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # M3: a worker 409 (busy) surfaces as a distinguishable ① 409 with the session-busy type —
    # NOT collapsed to 500, and NOT the env-not-running conflict type.
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=409))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.send(ENV_ID, "claude", HeadlessSendRequest(message="hi")))
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "session-busy"
    # The curated operator copy on this branch is unchanged by the §4c leak fix (it is the
    # problem `title` — this branch never carried a `detail`).
    assert exc.value.problem.title == "session is busy with an in-flight turn"
    assert exc.value.problem.detail is None


def test_env_not_running_409_is_distinct_conflict_type(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other half of M3: the controller's own env-not-running 409 keeps the `conflict` type,
    # so an ① driver tells "busy, re-poll" (session-busy) from "env down" (conflict) by type.
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.send(ENV_ID, "claude", HeadlessSendRequest(message="hi")))
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"


def test_get_log_forwards_head_tail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    resp = asyncio.run(svc.get_log(ENV_ID, "claude", 5, 10))

    assert resp.lines == ["[00:01] started", "[00:02] done"]
    assert worker.log_args == [(5, 10)]
    assert worker.calls == [("log", "10.0.0.7", TOKEN, "claude")]


def test_interrupt_proxies_with_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.interrupt(ENV_ID, "claude"))

    assert worker.calls == [("interrupt", "10.0.0.7", TOKEN, "claude")]


def test_status_forwards_wait_ms_and_returns_mode(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    snap = asyncio.run(svc.status(ENV_ID, "claude", 4000))

    assert snap.mode == SessionMode.headless
    assert snap.turn == 3
    assert worker.status_wait_ms == [4000]
    assert worker.calls == [("status", "10.0.0.7", TOKEN, "claude")]


def test_unknown_headless_name_passes_through_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=404))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.interrupt(ENV_ID, "ghost"))
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


# --- headless drive (slice 075) — the response SSE streaming passthrough (CT-30) --------

_SSE_BYTES = (
    b'event: log\ndata: {"line":"working","offset":12}\n\n'
    b'event: result\ndata: {"turn":1,"result":"done"}\n\n'
)


def _sse_response(body: bytes) -> httpx.Response:
    # A GENUINELY streaming 200 response (async-generator body) — a MockTransport response built
    # from eager `content=bytes` is marked stream-consumed, so aiter_raw() would raise; the real
    # worker stream is un-consumed, so the test must mimic that.
    async def stream() -> object:
        yield body

    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream())


def _sse_source(handler: object) -> ResponseStreamSource:
    # The REAL production stream factory over an httpx.MockTransport worker — exercises
    # open_response_stream + the status check + the raw-bytes passthrough end to end.
    return open_response_stream(httpx.AsyncClient(transport=httpx.MockTransport(handler)))  # type: ignore[arg-type]


async def _drain(
    svc: SessionService,
    name: str,
    wait_ms: int | None,
    offset: int | None,
    response_format: ResponseFormat | None = None,
) -> bytes:
    frames = await svc.response(ENV_ID, name, wait_ms, offset, response_format)
    chunks = [chunk async for chunk in frames]
    return b"".join(chunks)


def test_response_streams_worker_sse_through_unmodified(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return _sse_response(_SSE_BYTES)

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    out = asyncio.run(_drain(svc, "claude", None, None))

    assert out == _SSE_BYTES  # dumb passthrough — bytes are not re-framed
    assert seen["path"] == "/sessions/headless/claude/response"


def test_response_forwards_wait_ms_and_offset(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["waitMs"] = request.url.params.get("waitMs")
        seen["offset"] = request.url.params.get("offset")
        return _sse_response(_SSE_BYTES)

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    asyncio.run(_drain(svc, "claude", 5000, 42))

    assert seen == {"waitMs": "5000", "offset": "42"}


def test_response_sends_no_format_when_none_is_asked(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Absent, the worker picks its default (condensed): the controller adds no `format` of its own.
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        return _sse_response(_SSE_BYTES)

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    asyncio.run(_drain(svc, "claude", None, None))

    assert seen == {}


@pytest.mark.parametrize("response_format", ["condensed", "raw"])
def test_response_forwards_format(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    response_format: ResponseFormat,
) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        return _sse_response(_SSE_BYTES)

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    asyncio.run(_drain(svc, "claude", None, 7, response_format))

    assert seen == {"offset": "7", "format": response_format}


def test_response_streams_raw_frames_and_their_ids_through_unmodified(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A raw frame's data is claude's own line and its reconnect offset rides in `id:`; the
    # passthrough re-frames neither.
    raw = (
        b'event: raw\nid: 61\ndata: {"type":"system","subtype":"init","session_id":"s"}\n\n'
        b'event: raw\nid: 140\ndata: {"type":"stream_event","event":{"type":"message_start"}}\n\n'
        b'event: result\ndata: {"turn":1,"result":"done"}\n\n'
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(raw)

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    assert asyncio.run(_drain(svc, "claude", None, None, "raw")) == raw


def test_response_upstream_404_maps_to_404_no_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"type": "not-found", "title": "no", "status": 404})

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.response(ENV_ID, "ghost", None, None, None))
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


def test_response_upstream_409_maps_to_session_busy_no_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"type": "session-busy", "title": "busy", "status": 409})

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.response(ENV_ID, "claude", None, None, None))
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "session-busy"


def test_response_upstream_500_maps_to_internal_no_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"type": "internal", "title": "boom", "status": 500})

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.response(ENV_ID, "claude", None, None, None))
    assert exc.value.problem.status == 500
    assert exc.value.problem.type == "internal"


def test_response_open_transport_error_maps_to_502(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.response(ENV_ID, "claude", None, None, None))
    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"


def test_response_resolves_before_streaming(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A pre-stream failure (env not running) is a clean 409 with NO stream opened — the default
    # _no_stream source raises if it is ever reached, so a green run proves resolve ran first.
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.response(ENV_ID, "claude", None, None, None))
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"


class _RecordingStream:
    """A response-stream source that records teardown, so a caller-disconnect can be asserted to
    close the upstream httpx stream (the finally in SessionService._passthrough)."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.exited = False

    def __call__(self, *_args: object, **_kwargs: object) -> _RecordingStream:
        return self

    async def __aenter__(self) -> _RecordingStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.exited = True

    status_code = 200

    async def aiter_raw(self):  # noqa: ANN202 — async generator over the canned chunks
        for chunk in self._chunks:
            yield chunk

    async def aread(self) -> bytes:
        return b""


def test_response_disconnect_closes_upstream_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec = _RecordingStream([b"event: log\n", b"data: x\n\n"])
    svc = _service(config, settings, metadata_store, FakeWorker(), response_stream=rec)

    async def partial() -> bytes:
        frames = await svc.response(ENV_ID, "claude", None, None, None)
        it = frames.__aiter__()
        first = await it.__anext__()
        await it.aclose()  # the ① caller drops → StreamingResponse closes the generator
        return first

    first = asyncio.run(partial())

    assert first == b"event: log\n"
    assert rec.exited is True  # the upstream httpx stream context was exited (no leak)


# --- worker-op error mapping: operator-facing copy only (slice 085 §4c) ------------------


def test_worker_500_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The §4c leak: the httpx repr (worker URL + the MDN link) reached the operator verbatim
    through the problem ``detail``. Assert the leak is absent from the whole problem body — not
    that ``detail`` equals some new string, so this does not become a copy-editing test."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.start(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 500  # unchanged — the bot branches on type, not on detail
    assert problem.type == "internal"
    assert problem.title == "the session request failed inside the environment"
    assert problem.detail == ENV_REQUEST_FAILED_DETAIL  # curated prose, not the worker's text
    body = problem.model_dump_json()
    assert "http://" not in body
    assert "developer.mozilla.org" not in body
    # ...and the diagnostic is not merely dropped on the floor: the pod log has the raw text,
    # attributed to the env that failed.
    assert "http://10.0.0.7:44555/sessions" in caplog.text
    assert "developer.mozilla.org" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_worker_unreachable_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same posture for the transport half — a raw ``httpx`` transport message ("All connection
    attempts failed") is the same class of leak, and is logged rather than surfaced.

    The log line must name the env: unlike an ``HTTPStatusError``, whose message embeds the worker
    URL, a transport error names neither the env nor the pod IP. Without ``env=`` the operator's
    message and the log line together identify the failing environment less well than the leak
    they replaced."""
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.start(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.type == "worker-unreachable"
    assert problem.title == ENV_UNREACHABLE_TITLE
    assert problem.detail == ENV_UNREACHABLE_DETAIL
    assert "connection refused" in caplog.text  # the FakeWorker's raw transport message
    assert f"env={ENV_ID}" in caplog.text


def test_worker_proxy_copy_names_no_daemon_and_says_what_to_do() -> None:
    """The copy all three worker proxies share (sessions, projects, tunnel), pinned once.

    "worker" is the daemon's name and "pod" is how it is deployed; neither is a noun the person
    driving the environment has any use for. And a refusal that names no next step leaves them
    nothing to do — which is the defect this copy exists to remove."""
    for text in (
        ENV_NOT_READY_TITLE,
        ENV_NOT_READY_DETAIL,
        ENV_UNREACHABLE_TITLE,
        ENV_UNREACHABLE_DETAIL,
        ENV_REQUEST_FAILED_DETAIL,
    ):
        assert "worker" not in text
        assert "pod" not in text
    for detail in (ENV_NOT_READY_DETAIL, ENV_UNREACHABLE_DETAIL, ENV_REQUEST_FAILED_DETAIL):
        assert "try again" in detail


def test_worker_404_keeps_its_curated_copy(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """The curated branches are untouched by the leak fix."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=404))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.stop(ENV_ID, "ghost"))
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"
    assert exc.value.problem.title == "session not found"


def test_curated_worker_4xx_logs_below_warning(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A worker 409 (send to a busy session) is an ordinary, expected outcome whose curated title
    already tells the operator what happened. Its raw text is still recorded, but at ``debug`` —
    logging every busy reply at WARNING, full httpx message and MDN link included, would bury the
    genuine failures this change is meant to make findable."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=409))

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException):
            asyncio.run(svc.send(ENV_ID, "claude", HeadlessSendRequest(message="hi")))

    levels = [r.levelno for r in caplog.records if r.name == "kubecoder_controller.sessions"]
    assert levels == [logging.DEBUG]
    assert "developer.mozilla.org" in caplog.text  # ...but the diagnostic is not lost
    assert f"env={ENV_ID}" in caplog.text


def test_response_stream_failure_logs_the_worker_problem_body(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SSE leg has no ``httpx`` exception to stringify — ``raise_for_status`` never runs on it.
    The worker's problem body, which this leg already drains to release the connection, is the only
    error text it has, so that is what reaches the log. Otherwise a failed stream would be the one
    worker-origin failure with nothing on either surface."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500, json={"type": "internal", "title": "claude binary missing", "status": 500}
        )

    svc = _service(
        config, settings, metadata_store, FakeWorker(), response_stream=_sse_source(handler)
    )

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.response(ENV_ID, "claude", None, None, None))

    assert exc.value.problem.status == 500
    # Curated prose, and the worker's own words are not in it...
    assert exc.value.problem.detail == ENV_REQUEST_FAILED_DETAIL
    assert "claude binary missing" not in exc.value.problem.model_dump_json()
    assert "claude binary missing" in caplog.text  # ...they are in the log
    assert f"env={ENV_ID}" in caplog.text


# --- the control token comes from the one fail-closed reader (slice 064) -----------------


def test_sessions_502_when_control_token_absent(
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

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.sessions"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.list(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.type == "worker-unreachable"
    assert problem.title == ENV_NOT_READY_TITLE
    assert problem.detail == ENV_NOT_READY_DETAIL
    assert "no control token" in caplog.text
    assert f"env={ENV_ID}" in caplog.text
    assert worker.calls == []


def test_sessions_502_when_control_secret_unreadable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """The Secret READ failing (non-404) is the same refusal, not a 500 —
    ``auth.read_control_token`` is fail-closed and an unreadable control token is exactly what
    502 ``worker-unreachable`` covers."""
    core = UnreadableSecretCoreV1()
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, core=core)

    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list(ENV_ID))

    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"
    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted, then failed closed
    assert worker.calls == []
