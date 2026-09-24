from __future__ import annotations

import asyncio
import base64
import logging
from types import SimpleNamespace

import httpx
import pytest

from kubecoder_contracts import ProjectCommandResult, ProjectListResponse, ProjectView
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
from kubecoder_controller.projects import ProjectService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import FakeCoreV1, UnreadableSecretCoreV1, make_store, write_env

ENV_ID = "pvginkel-da-abc123"
TOKEN = "control-token-xyz"


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    """The exception ``raise_for_status`` itself raises — its message carries the worker URL and
    the MDN status link, the text slice 085 §4 saw leak onto the operator-facing problem."""
    request = httpx.Request("POST", "http://10.0.0.7:44555/projects/build")
    response = httpx.Response(status, request=request)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        response.raise_for_status()
    return exc.value


class FakeWorker:
    def __init__(
        self,
        *,
        unreachable: bool = False,
        http_status: int | None = None,
        result: ProjectCommandResult | None = None,
    ) -> None:
        self.unreachable = unreachable
        self.http_status = http_status
        self.result = result or ProjectCommandResult(
            ok=True, exit_code=0, output="root: build    [OK]\n", nothing_ran=False
        )
        self.calls: list[tuple[str, str, str]] = []
        self.run_args: list[tuple[str, str | None]] = []

    async def list_projects(self, pod_ip: str, token: str) -> ProjectListResponse:
        self._do("list", pod_ip, token)
        return ProjectListResponse(
            projects=[
                ProjectView(
                    project="root", description="the monorepo", cwd="KubeCoder", repo="KubeCoder"
                ),
                ProjectView(project="worker", cwd="KubeCoder/worker", repo="KubeCoder"),
            ]
        )

    async def run_project_command(
        self, pod_ip: str, token: str, verb: str, project: str | None
    ) -> ProjectCommandResult:
        self.run_args.append((verb, project))
        self._do("run", pod_ip, token)
        return self.result

    def _do(self, op: str, pod_ip: str, token: str) -> None:
        self.calls.append((op, pod_ip, token))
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
    core: FakeCoreV1 | None = None,
) -> ProjectService:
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
    return ProjectService(store, cache, K8sClient("kubecoder-prd", core, None), worker)


def test_list_proxies_to_worker_with_pod_ip_and_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.list(ENV_ID))

    assert [p.project for p in result.projects] == ["root", "worker"]
    assert result.projects[0].repo == "KubeCoder"
    assert worker.calls == [("list", "10.0.0.7", TOKEN)]


def test_run_forwards_verb_and_selector(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.run(ENV_ID, "build", "worker"))

    assert result.ok is True
    assert worker.run_args == [("build", "worker")]
    assert worker.calls == [("run", "10.0.0.7", TOKEN)]


def test_run_without_selector_carries_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker)

    asyncio.run(svc.run(ENV_ID, "test", None))

    assert worker.run_args == [("test", None)]


def test_failing_command_is_200_ok_false_passthrough(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A command that RUNS but FAILS is a normal result (ok=false, nonzero exitCode) — NOT an
    # error. The proxy returns it verbatim; it never becomes an HTTP error.
    worker = FakeWorker(
        result=ProjectCommandResult(
            ok=False, exit_code=1, output="worker: go test ./...    [FAILED]\n", nothing_ran=False
        )
    )
    svc = _service(config, settings, metadata_store, worker)

    result = asyncio.run(svc.run(ENV_ID, "test", "worker"))

    assert result.ok is False
    assert result.exit_code == 1
    assert "FAILED" in result.output


def test_projects_404_when_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker())
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_projects_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list(ENV_ID))
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"


def test_projects_502_when_no_pod_ip(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pre-flight guard refuses in the shared not-ready copy — the internal wait state it
    fired on is a diagnostic and goes to the log instead."""
    svc = _service(config, settings, metadata_store, FakeWorker(), pod_ip=None)

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.projects"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.list(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.title == ENV_NOT_READY_TITLE
    assert problem.detail == ENV_NOT_READY_DETAIL
    assert "no pod IP yet" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_projects_502_when_worker_unreachable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.run(ENV_ID, "build", None))
    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"


def test_run_unknown_verb_or_component_passes_through_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A worker 404 (unknown {verb} or a selector naming no component) → controller 404 not-found.
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=404))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.run(ENV_ID, "nope", None))
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


def test_run_malformed_manifest_passes_through_500(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A worker 500 (malformed .kubecoder/project.yaml) → controller 500 internal.
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list(ENV_ID))
    assert exc.value.problem.status == 500
    assert exc.value.problem.type == "internal"


# --- worker-op error mapping: operator-facing copy only (slice 085 §4c) ------------------


def test_worker_500_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same posture as the session proxy: the httpx repr never reaches the operator, and the
    raw text lands in the pod log instead."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=500))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.projects"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.run(ENV_ID, "build", None))

    problem = exc.value.problem
    assert problem.status == 500
    assert problem.type == "internal"
    assert problem.title == "the project command failed inside the environment"
    assert problem.detail == ENV_REQUEST_FAILED_DETAIL  # curated prose, not the worker's text
    body = problem.model_dump_json()
    assert "http://" not in body
    assert "developer.mozilla.org" not in body
    assert "http://10.0.0.7:44555/projects/build" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_worker_unreachable_problem_carries_no_raw_exception_text(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As in the session proxy, the transport error's message names neither the env nor the pod
    IP, so the log line has to carry the env itself."""
    svc = _service(config, settings, metadata_store, FakeWorker(unreachable=True))

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.projects"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.list(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 502
    assert problem.type == "worker-unreachable"
    assert problem.title == ENV_UNREACHABLE_TITLE
    assert problem.detail == ENV_UNREACHABLE_DETAIL
    assert "connection refused" in caplog.text
    assert f"env={ENV_ID}" in caplog.text


def test_curated_worker_404_logs_below_warning(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unknown verb/component is an ordinary client-side outcome with curated operator copy —
    its raw text is recorded at ``debug``, not as a warning."""
    svc = _service(config, settings, metadata_store, FakeWorker(http_status=404))

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.projects"):
        with pytest.raises(ProblemException):
            asyncio.run(svc.run(ENV_ID, "nope", None))

    levels = [r.levelno for r in caplog.records if r.name == "kubecoder_controller.projects"]
    assert levels == [logging.DEBUG]
    assert f"env={ENV_ID}" in caplog.text


# --- the control token comes from the one fail-closed reader (slice 064) -----------------


def test_projects_502_when_control_token_absent(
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

    with caplog.at_level(logging.DEBUG, logger="kubecoder_controller.projects"):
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


def test_projects_502_when_control_secret_unreadable(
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
