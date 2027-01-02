from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from kubecoder_contracts import Manifest, ProjectCommandResult
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import (
    ENV_NOT_READY_DETAIL,
    ENV_NOT_READY_TITLE,
    ENV_REQUEST_FAILED_DETAIL,
    ENV_UNREACHABLE_DETAIL,
    ENV_UNREACHABLE_TITLE,
    ProblemException,
)
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache, live_pod_from_obj
from kubecoder_controller.metadata import EnvMode, EnvOp, MetadataStore
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.projects import ProjectService
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.testing import storage_aligned_config
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    SAMPLE_DEPLOYMENT_ID,
    FakeCoreV1,
    UnreadableSecretCoreV1,
    fake_secret_catalog,
    make_store,
    write_env,
)

ENV_ID = "pvginkel-da-abc123"
REPO = "pvginkel/DA"
TOKEN = "control-token-xyz"
SHARED_URL = "https://github.com/netide/Thing.git"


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
    manifest: dict[str, Any] | None = None,
    composed: dict[str, Any] | None = None,
) -> ProjectService:
    """``composed`` is the manifest a running env's pod was composed from: the real composer
    builds its ConfigMap and pod, and the cache holds that pod as the watch would lift it.
    ``manifest`` is the ``config.yaml`` on disk now."""
    cache = LiveCache()
    core = core or FakeCoreV1()
    write_env(meta, ENV_ID, REPO, op=EnvOp.create, manifest=manifest)
    if running:
        pod = LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip)
        if composed is not None:
            composer = PodComposer(
                config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
            )
            built = composer.compose(
                ENV_ID,
                REPO,
                Manifest.model_validate({"cwd": "DA", **composed}),
                TOKEN,
                f"{ENV_ID}.self-tok",
                "checksum-key",
                None,
                catalog_names=composer.catalog_names(),
            )
            core.config_maps[naming.env_config_map_name(ENV_ID)] = built.config_map(None)
            pod = dataclasses.replace(
                live_pod_from_obj(built.pod), phase="Running", ready=True, pod_ip=pod_ip
            )
        cache.set_pod(ENV_ID, pod)
    if with_secret:
        core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(TOKEN.encode()).decode()}
        )
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    aligned = storage_aligned_config(config, meta.root)
    return ProjectService(
        store,
        cache,
        K8sClient("kubecoder-prd", core, None),
        worker,
        StorageManager(aligned),
        aligned.github.clone_host,
    )


def _work(meta: MetadataStore) -> Path:
    return meta.env_dir(ENV_ID) / "work"


def _shared_clone(config: ControllerConfig, meta: MetadataStore, url: str) -> Path:
    storage = StorageManager(storage_aligned_config(config, meta.root))
    return storage.shared_repo_dir(ENV_ID, repo_slug(url, config.github.clone_host))


def _project_yaml(checkout: Path, body: str) -> None:
    path = checkout / ".kubecoder" / "project.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _rows(svc: ProjectService) -> list[tuple[str, str | None, str, str]]:
    result = asyncio.run(svc.list(ENV_ID))
    return [(p.project, p.description, p.cwd, p.repo) for p in result.projects]


_EXTRAS = {
    "repos": [
        {"url": "https://github.com/o/vendor", "path": "lib/vendor"},
        {"url": SHARED_URL, "path": "libs/thing", "shared": True},
    ]
}


# --- the listing: the controller's own, off the share (slice 238) -----------------------


def test_list_rows_follow_repo_order_then_file_order_without_a_worker_call(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """A running env's listing walks its composed repos — the primary, a multi-segment extra and a
    shared repo read from the project's clone — in composed order, each repo's components in file
    order. The worker is never dialled."""
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, manifest=_EXTRAS, composed=_EXTRAS)
    _project_yaml(
        _work(metadata_store) / "DA",
        "projects:\n  worker:\n    build: go build\n  root:\n    description: the monorepo\n",
    )
    _project_yaml(_work(metadata_store) / "lib/vendor", "projects:\n  root: {}\n")
    _project_yaml(_shared_clone(config, metadata_store, SHARED_URL), "projects:\n  core: {}\n")

    assert _rows(svc) == [
        ("worker", None, "DA/worker", "DA"),
        ("root", "the monorepo", "DA", "DA"),
        ("root", None, "lib/vendor", "lib/vendor"),
        ("core", None, "libs/thing/core", "libs/thing"),
    ]
    assert worker.calls == []


@pytest.mark.parametrize(
    ("component", "cwd"),
    [
        ("root:\n    build: make", "DA"),  # root = the repo root
        ("web:\n    build: make", "DA/web"),  # the component key's folder
        ("web:\n    cwd: src/web", "DA/src/web"),  # a relative cwd joins under the repo
        ("web:\n    cwd: ./src/../app/", "DA/app"),  # …cleaned, as filepath.Join cleans
        ("web:\n    cwd: /opt/web", "/opt/web"),  # an absolute cwd is used verbatim
        ("web:\n    cwd: /work/Other", "Other"),  # …and still renders /work-relative
        ("web:\n    cwd: ''", "DA/web"),  # an empty cwd is the default
    ],
)
def test_list_resolves_cwd_as_the_worker_does(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    component: str,
    cwd: str,
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    _project_yaml(_work(metadata_store) / "DA", f"projects:\n  {component}\n")

    assert [row[2] for row in _rows(svc)] == [cwd]


def test_list_answers_for_a_stopped_env_from_its_declared_repos(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """No pod, no 409: a stopped env lists the repos its config.yaml declares now, a shared one read
    from the project's clone of it."""
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker, running=False, manifest=_EXTRAS)
    _project_yaml(_work(metadata_store) / "DA", "projects:\n  root: {}\n")
    _project_yaml(_work(metadata_store) / "lib/vendor", "projects:\n  root: {}\n")
    _project_yaml(_shared_clone(config, metadata_store, SHARED_URL), "projects:\n  core: {}\n")

    assert _rows(svc) == [
        ("root", None, "DA", "DA"),
        ("root", None, "lib/vendor", "lib/vendor"),
        ("core", None, "libs/thing/core", "libs/thing"),
    ]
    assert worker.calls == []


@pytest.mark.parametrize(
    "on_disk",
    [
        {"repos": [{"url": "https://github.com/o/added", "path": "added"}]},  # gained + lost one
        {},  # lost them all
        {"repos": "not-a-list"},  # broke
    ],
)
def test_running_list_walks_the_composed_repos_whatever_config_yaml_says_now(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    on_disk: dict[str, Any],
) -> None:
    svc = _service(
        config, settings, metadata_store, FakeWorker(), manifest=on_disk, composed=_EXTRAS
    )
    for checkout in ("DA", "lib/vendor", "added"):
        _project_yaml(_work(metadata_store) / checkout, "projects:\n  root: {}\n")
    _project_yaml(_shared_clone(config, metadata_store, SHARED_URL), "projects:\n  root: {}\n")

    assert [row[3] for row in _rows(svc)] == ["DA", "lib/vendor", "libs/thing"]


def test_running_list_reads_a_shared_repo_from_its_clone_not_the_work_mountpoint(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """The per-env ``work/<path>`` of a shared repo is only the mountpoint the clone covers in the
    pod; a file there is not what the pod sees."""
    svc = _service(
        config, settings, metadata_store, FakeWorker(), manifest=_EXTRAS, composed=_EXTRAS
    )
    _project_yaml(_work(metadata_store) / "libs/thing", "projects:\n  shadowed: {}\n")
    _project_yaml(_shared_clone(config, metadata_store, SHARED_URL), "projects:\n  core: {}\n")

    assert [row[0] for row in _rows(svc)] == ["core"]


def test_stopped_list_with_an_invalid_config_yaml_lists_the_primary_alone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(
        config, settings, metadata_store, FakeWorker(), running=False, manifest={"repos": 7}
    )
    _project_yaml(_work(metadata_store) / "DA", "projects:\n  root: {}\n")
    _project_yaml(_work(metadata_store) / "lib/vendor", "projects:\n  root: {}\n")

    assert [row[3] for row in _rows(svc)] == ["DA"]


def test_recovery_env_lists_the_primary_alone_whatever_config_yaml_names(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False, manifest=_EXTRAS)
    metadata_store.set_mode(ENV_ID, EnvMode.recovery, "refused")
    _project_yaml(_work(metadata_store) / "DA", "projects:\n  root: {}\n")
    _project_yaml(_work(metadata_store) / "lib/vendor", "projects:\n  root: {}\n")

    assert [row[3] for row in _rows(svc)] == ["DA"]


def test_repos_without_a_checkout_or_a_project_yaml_contribute_no_rows(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """``lib/vendor`` has a checkout and no project.yaml, the shared repo has no clone at all, and
    an empty project.yaml is a componentless one — none of them is an error."""
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False, manifest=_EXTRAS)
    _project_yaml(_work(metadata_store) / "DA", "# nothing yet\n")
    (_work(metadata_store) / "lib/vendor").mkdir(parents=True)

    assert _rows(svc) == []


def test_stopped_list_skips_a_shared_repo_whose_url_names_no_clone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    manifest = {"repos": [{"url": "https://gitlab.com/o/r", "path": "r", "shared": True}]}
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False, manifest=manifest)
    _project_yaml(_work(metadata_store) / "DA", "projects:\n  root: {}\n")
    _project_yaml(_work(metadata_store) / "r", "projects:\n  root: {}\n")

    assert [row[3] for row in _rows(svc)] == ["DA"]


@pytest.mark.parametrize(
    ("body", "rows"),
    [
        ("projects:\n  # root:\n  #   build: make\n", []),  # a null `projects:`
        ("projects:\n  web: {}\n  docs:\n", [("web", None, "DA/web"), ("docs", None, "DA/docs")]),
        ("autopatch:\n  cycle: weekly\n", []),  # the cadence's form is not checked
        ("autopatch: {}\n", []),
        ("autopatch:\n  cycle:\n", []),
        ("projects:\n  root:\n    description: 2024\n", [("root", "2024", "DA")]),
        ("projects:\n  root:\n    description: 1.50\n", [("root", "1.50", "DA")]),
        ("projects:\n  root:\n    description: 2024-01-01\n", [("root", "2024-01-01", "DA")]),
        ("projects:\n  root:\n    description: yes\n", [("root", "yes", "DA")]),
        ("projects:\n  root:\n    cwd: 2024\n", [("root", None, "DA/2024")]),
        ("projects:\n  on: {}\n  1: {}\n", [("on", None, "DA/on"), ("1", None, "DA/1")]),
        ("projects:\n  web:\n    build: [make, 42, true]\n", [("web", None, "DA/web")]),
        ("projects:\n  web:\n    build:\n      - make\n      -\n", [("web", None, "DA/web")]),
        ("projects:\n  web:\n    build: 42\n", [("web", None, "DA/web")]),
        ("projects:\n  root:\n    description: !!float 1.50\n", [("root", "1.50", "DA")]),
        ("projects:\n  root:\n    description: !!int 0x10\n", [("root", "0x10", "DA")]),
        ("projects:\n  root:\n    description: !!bool true\n", [("root", "true", "DA")]),
        (
            "projects:\n  root:\n    description: !!timestamp 2024-01-01\n",
            [("root", "2024-01-01", "DA")],
        ),
        ("projects:\n  root:\n    cwd: !!int 7\n", [("root", None, "DA/7")]),
        ("projects:\n  !!int 1: {}\n", [("1", None, "DA/1")]),
        (
            "projects:\n  a: &a\n    cwd: x\n  b:\n    <<: *a\n",
            [("a", None, "DA/x"), ("b", None, "DA/x")],
        ),
        ("projects:\n  web: {}\n---\n: : [\n", [("web", None, "DA/web")]),  # the first document
    ],
)
def test_list_accepts_every_project_yaml_the_worker_reader_accepts(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    body: str,
    rows: list[tuple[str, str | None, str]],
) -> None:
    """The rows the worker's Go reader (yaml.v3) gives each file: a scalar reads as its literal
    text, a null as the empty value, and only the first YAML document is read."""
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    _project_yaml(_work(metadata_store) / "DA", body)

    assert _rows(svc) == [(*row, "DA") for row in rows]


@pytest.mark.parametrize(
    ("body", "rows"),
    [
        ("projects:\n  root:\n    bogus: 1\n", [("root", None, "DA")]),
        ("projects:\n  web:\n    build: {make: 1}\n    jenkins: [x]\n", [("web", None, "DA/web")]),
        ("autopatch:\n  cycle: [2w]\nextra: 1\n", []),
    ],
)
def test_list_ignores_what_a_row_does_not_read(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    body: str,
    rows: list[tuple[str, str | None, str]],
) -> None:
    """Keys and fields no row reads are the worker reader's to refuse, not the listing's."""
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    _project_yaml(_work(metadata_store) / "DA", body)

    assert _rows(svc) == [(*row, "DA") for row in rows]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("projects: [\n", "while parsing"),  # not YAML
        ("- a list\n", "(document root)"),  # not a mapping
        ("projects:\n  a: {}\n  'a': {}\n", "already defined"),  # a duplicate key, at any level
        ("projects:\n  a:\n    build: x\n    build: y\n", "already defined"),
        ("projects: {}\nprojects: {}\n", "already defined"),
    ],
)
def test_a_malformed_project_yaml_in_any_repo_fails_the_whole_list_500(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    body: str,
    reason: str,
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False, manifest=_EXTRAS)
    _project_yaml(_work(metadata_store) / "DA", "projects:\n  root: {}\n")
    _project_yaml(_work(metadata_store) / "lib/vendor", body)

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.projects"):
        with pytest.raises(ProblemException) as exc:
            asyncio.run(svc.list(ENV_ID))

    problem = exc.value.problem
    assert problem.status == 500
    assert problem.type == "internal"
    assert problem.detail is not None
    assert problem.detail.startswith("lib/vendor/.kubecoder/project.yaml: ")
    assert reason in problem.detail
    assert f"env={ENV_ID}" in caplog.text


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


@pytest.mark.parametrize("op", ["list", "run"])
def test_projects_404_when_unknown_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, op: str
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker())
    call = svc.list if op == "list" else lambda env_id: svc.run(env_id, "build", None)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(call("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_run_409_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, FakeWorker(), running=False)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.run(ENV_ID, "build", None))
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
            asyncio.run(svc.run(ENV_ID, "build", None))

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
        asyncio.run(svc.run(ENV_ID, "build", None))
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
            asyncio.run(svc.run(ENV_ID, "build", None))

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
            asyncio.run(svc.run(ENV_ID, "build", None))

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
        asyncio.run(svc.run(ENV_ID, "build", None))

    assert exc.value.problem.status == 502
    assert exc.value.problem.type == "worker-unreachable"
    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted, then failed closed
    assert worker.calls == []
