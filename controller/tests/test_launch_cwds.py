"""The controller's launch-folder list (slice 260): the shared fixture's rule run through the
production computation with real git, the inputs each env status is read from, and the read's
bounds — a repo's config runs nothing, another user's checkout lists, nothing outside the pod's
``/work`` is reached, a git directory that blocks costs its repo alone, and nothing is written."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from kubecoder_contracts import Manifest, SessionCwdsResponse
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.launch_cwds import (
    LaunchCwdService,
    LaunchInputs,
    compare_names,
    launch_cwds,
)
from kubecoder_controller.live import LiveCache, WorkerStatusCache, live_pod_from_obj
from kubecoder_controller.metadata import EnvMode, EnvOp, MetadataStore
from kubecoder_controller.pod_paths import WORK_ROOT, Mount, PodView
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.testing import storage_aligned_config

from .conftest import (
    SAMPLE_DEPLOYMENT_ID,
    FakeCoreV1,
    fake_secret_catalog,
    git_checkout,
    make_store,
    write_env,
)

FIXTURE = Path(__file__).resolve().parents[2] / "contracts_fixtures" / "launch_cwds.json"

ENV_ID = "pvginkel-da-abc123"
REPO = "pvginkel/DA"
SHARED_URL = "https://github.com/netide/Thing.git"


@pytest.fixture(autouse=True)
def _git_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real git, with the host's global and system config kept out of the layout and out of the
    code under test, which runs git with this process's environment: git's defaults are what the
    answers assume. A missing git fails the test — a drift gate that skips holds nothing."""
    if shutil.which("git") is None:
        pytest.fail("the launch-folder list runs real git, and none is on PATH")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


# --- the shared fixture ------------------------------------------------------------------


class _Strict(BaseModel):
    # A key this runner does not know would lay out less than the case means.
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Link(_Strict):
    path: str
    target: str  # taken as written


class _Repo(_Strict):
    path: str
    commit: list[str] = []
    stage: list[str] = []


class _Work(_Strict):
    dirs: list[str] = []
    files: list[str] = []
    links: list[_Link] = []
    repos: list[_Repo] = []


class _Want(_Strict):
    cwds: list[str]
    configuredCwd: str  # the fixture's own key


class _Case(_Strict):
    name: str
    repoDirs: list[str]
    cwd: str
    work: _Work
    want: _Want


class _Fixture(_Strict):
    notes: list[str]
    cases: list[_Case]


def _landing(path: str) -> str:
    """``path`` if config.yaml's landing-path rule takes it — relative, no ``.`` or ``..`` segment —
    which holds a case to what a composed env can carry and its layout inside the work root."""
    if not path.strip() or path.startswith("/") or {".", ".."} & set(path.split("/")):
        raise AssertionError(f"{path!r} is not a relative path without a '.' or '..' segment")
    return path


def _cases() -> list[_Case]:
    fixture = _Fixture.model_validate_json(FIXTURE.read_text(encoding="utf-8"))
    names = [case.name for case in fixture.cases]
    assert names and all(names) and len(set(names)) == len(names), names
    for case in fixture.cases:
        assert case.repoDirs and case.want.configuredCwd, case.name
        for path in [*case.repoDirs, case.cwd]:
            _landing(path)
    return fixture.cases


CASES = _cases()


def _lay_out(work: Path, layout: _Work) -> None:
    """A case's work root, in the fixture's order: dirs, files, links, then each repo."""
    for rel in layout.dirs:
        (work / _landing(rel)).mkdir(parents=True, exist_ok=True)
    for rel in layout.files:
        path = work / _landing(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    for link in layout.links:
        path = work / _landing(link.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(link.target)
    for repo in layout.repos:
        git_checkout(
            work / _landing(repo.path),
            commit=[_landing(rel) for rel in repo.commit],
            stage=[_landing(rel) for rel in repo.stage],
        )


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_launch_cwds_fixture(tmp_path: Path, case: _Case) -> None:
    """The controller half of the launch-folder drift gate: each case's folders, laid out as the
    work root, run through the production computation, its answer already in surface ①'s form."""
    work = tmp_path / "work"
    work.mkdir()
    _lay_out(work, case.work)

    answer = _answer(work, case.repoDirs, case.cwd)

    assert (answer.cwds, answer.configured_cwd) == (case.want.cwds, case.want.configuredCwd)


def test_the_name_order_lowers_one_character_for_one() -> None:
    """Go's ``unicode.ToLower`` maps U+0130 to ``i`` alone, where ``str.lower`` gives two
    characters; the fixture's names cannot pin that, and the worker's ``compareNames`` answers
    these."""
    assert compare_names("İz", "i\u0308") == -1
    assert compare_names("i\u0308", "İz") == 1


# --- the read over one work root ---------------------------------------------------------


def _answer(work: Path, repo_dirs: list[str], cwd: str | None = None) -> SessionCwdsResponse:
    """The list over the work root ``work``, mounted at ``/work`` with nothing over it."""
    view = PodView([Mount(WORK_ROOT, work)])
    return launch_cwds(LaunchInputs(repo_dirs, cwd or repo_dirs[0], view))


def _listed_by_plain_git(folder: Path) -> subprocess.CompletedProcess[str]:
    """``git ls-files`` as git's own discovery finds the repo from ``folder``."""
    return subprocess.run(
        ["git", "-C", str(folder), "ls-files"], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("through_include", [False, True], ids=["config", "include.path"])
def test_a_repos_own_fsmonitor_runs_nothing(tmp_path: Path, through_include: bool) -> None:
    work = tmp_path / "work"
    repo = work / "Repo"
    git_checkout(repo, commit=["CLAUDE.md", "docs/CLAUDE.md"])
    trace = tmp_path / "trace"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\necho ran >> '{trace}'\n", encoding="utf-8")
    hook.chmod(0o755)
    holder = repo / ".git" / ("fsmonitor.cfg" if through_include else "config")
    subprocess.run(
        ["git", "config", "--file", str(holder), "core.fsmonitor", str(hook)], check=True
    )
    if through_include:
        subprocess.run(["git", "-C", str(repo), "config", "include.path", holder.name], check=True)
    # The hook is live: git runs it on a plain listing of this repo.
    assert _listed_by_plain_git(repo).returncode == 0
    assert trace.exists()
    trace.unlink()

    assert _answer(work, ["Repo"]).cwds == ["Repo", "Repo/docs"]
    assert not trace.exists()


def test_another_users_checkout_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """git refuses a repository another user owns unless protected config allows it, and the
    controller runs as root over checkouts the env's user owns. The read hands git the git
    directory it located in pod space, which git does not hold to its ownership check — it checks
    only a repository it discovered itself. A read that left the repo to git's discovery would list
    nothing here, with the host's config kept out."""
    work = tmp_path / "work"
    git_checkout(work / "Repo", commit=["CLAUDE.md", "docs/CLAUDE.md"])
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    refused = subprocess.run(
        ["git", "-C", str(work / "Repo"), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode != 0
    assert "dubious ownership" in refused.stderr

    assert _answer(work, ["Repo"]).cwds == ["Repo", "Repo/docs"]


def test_a_worktree_naming_its_git_dir_inside_work_lists_as_in_the_pod(tmp_path: Path) -> None:
    """``git worktree add`` writes the pod path of the git directory into the ``.git`` file, a
    path the controller's own filesystem does not have."""
    work = tmp_path / "work"
    git_checkout(work / "Repo", commit=["CLAUDE.md"])
    subprocess.run(
        ["git", "-C", str(work / "Repo"), "worktree", "add", "-q", "-b", "side", str(work / "wt")],
        capture_output=True,
        check=True,
    )
    git_checkout(work / "wt", commit=["docs/CLAUDE.md"])
    (work / "wt" / ".git").write_text("gitdir: /work/Repo/.git/worktrees/wt\n", encoding="utf-8")
    assert _listed_by_plain_git(work / "wt").returncode != 0

    assert _answer(work, ["Repo"]).cwds == ["Repo", "wt", "wt/docs"]


def test_nothing_outside_work_is_reached(tmp_path: Path) -> None:
    """A ``.git`` file or link, or a configured folder's link, that leads out of ``/work`` — each
    reaching a repo on the controller's own filesystem — contributes nothing."""
    elsewhere = tmp_path / "elsewhere"
    git_checkout(elsewhere, commit=["CLAUDE.md", "secret/CLAUDE.md"])
    work = tmp_path / "work"
    git_checkout(work / "Repo", commit=["CLAUDE.md"])
    for folder, gitfile in (
        ("ByFile", f"gitdir: {elsewhere}/.git\n"),
        ("Climbing", "gitdir: ../../elsewhere/.git\n"),
    ):
        (work / folder).mkdir()
        (work / folder / ".git").write_text(gitfile, encoding="utf-8")
    (work / "ByLink").mkdir()
    (work / "ByLink" / ".git").symlink_to(elsewhere / ".git")
    (work / "Out").symlink_to(elsewhere)
    (work / "OutRelative").symlink_to("../elsewhere")
    for folder in ("ByFile", "Climbing", "ByLink", "Out", "OutRelative"):
        assert "secret/CLAUDE.md" in _listed_by_plain_git(work / folder).stdout

    assert _answer(work, ["Repo", "Out", "OutRelative"]).cwds == ["Repo"]


def test_the_search_for_a_repo_never_climbs_above_work(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    git_checkout(outer, commit=["work/Plain/CLAUDE.md", "work/CLAUDE.md"])
    work = outer / "work"
    assert _listed_by_plain_git(work / "Plain").stdout == "CLAUDE.md\n"

    assert _answer(work, ["Plain"]).cwds == []


def _within(seconds: float, call: Callable[[], Any]) -> Any:
    """``call()``'s result, failing the test where it is still blocked after ``seconds``."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["result"] = call()
        except BaseException as exc:  # handed back to the test thread
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"the read is still blocked after {seconds}s"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


@pytest.mark.parametrize("fifo", [".git/index", ".git/HEAD", ".git"])
def test_a_git_dir_that_blocks_costs_its_repo_alone(tmp_path: Path, fifo: str) -> None:
    work = tmp_path / "work"
    git_checkout(work / "Stuck", commit=["CLAUDE.md"])
    git_checkout(work / "Fine", commit=["CLAUDE.md"])
    target = work / "Stuck" / fifo
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    os.mkfifo(target)
    inputs = LaunchInputs(["Stuck", "Fine"], "Stuck", PodView([Mount(WORK_ROOT, work)]))

    answer = _within(30, lambda: launch_cwds(inputs, git_timeout=0.5))

    assert answer.cwds == ["Fine"]


def _snapshot(root: Path) -> dict[str, tuple[int, bytes | None]]:
    return {
        str(path.relative_to(root)): (
            path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() and not path.is_symlink() else None,
        )
        for path in [root, *root.rglob("*")]
    }


def test_the_read_writes_nothing_into_the_checkouts(tmp_path: Path) -> None:
    work = tmp_path / "work"
    git_checkout(work / "Repo", commit=["CLAUDE.md", "notes.txt"])
    notes = work / "Repo" / "notes.txt"
    notes.write_text("changed since the index recorded it\n", encoding="utf-8")
    os.utime(notes, ns=(1, 1))
    before = _snapshot(work)

    assert _answer(work, ["Repo"]).cwds == ["Repo"]

    assert _snapshot(work) == before


# --- the service: the inputs per env status ----------------------------------------------


def _service(
    config: ControllerConfig,
    settings: Settings,
    meta: MetadataStore,
    *,
    manifest: dict[str, Any] | None = None,
    composed: dict[str, Any] | None = None,
    op: EnvOp = EnvOp.stop,
    core: FakeCoreV1 | None = None,
) -> LaunchCwdService:
    """``manifest`` is the ``config.yaml`` on disk now. ``composed`` makes the env running, its pod
    composed from that manifest by the real composer: the env ConfigMap and the pod the watch
    would lift."""
    cache = LiveCache()
    core = core or FakeCoreV1()
    write_env(
        meta, ENV_ID, REPO, op=EnvOp.create if composed is not None else op, manifest=manifest
    )
    if composed is not None:
        composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
        built = composer.compose(
            ENV_ID,
            REPO,
            Manifest.model_validate({"cwd": "DA", **composed}),
            "control-token",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        )
        core.config_maps[naming.env_config_map_name(ENV_ID)] = built.config_map(None)
        pod = live_pod_from_obj(built.pod)
        cache.set_pod(
            ENV_ID, dataclasses.replace(pod, phase="Running", ready=True, pod_ip="10.9.9.9")
        )
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    aligned = storage_aligned_config(config, meta.root)
    return LaunchCwdService(
        aligned, store, cache, K8sClient("kubecoder-prd", core, None), StorageManager(aligned)
    )


def _work(meta: MetadataStore) -> Path:
    return meta.env_dir(ENV_ID) / "work"


def _shared_clone(config: ControllerConfig, meta: MetadataStore) -> Path:
    storage = StorageManager(storage_aligned_config(config, meta.root))
    return storage.shared_repo_dir(ENV_ID, repo_slug(SHARED_URL, config.github.clone_host))


def _list(svc: LaunchCwdService) -> tuple[list[str], str]:
    answer = asyncio.run(svc.list(ENV_ID))
    return answer.cwds, answer.configured_cwd


_EXTRAS = [
    {"url": "https://github.com/o/vendor", "path": "lib/vendor"},
    {"url": SHARED_URL, "path": "libs/thing", "shared": True},
]


def _checkouts(config: ControllerConfig, meta: MetadataStore) -> None:
    """The primary, an extra two levels down, the project's clone of the shared repo beside a repo
    at the work mountpoint it covers in the pod, and a repo one level under ``/work`` no
    configuration names."""
    work = _work(meta)
    git_checkout(work / "DA", commit=["CLAUDE.md", "docs/CLAUDE.md"])
    git_checkout(work / "lib/vendor", commit=["CLAUDE.md"])
    git_checkout(work / "lib/added", commit=["CLAUDE.md"])
    git_checkout(_shared_clone(config, meta), commit=["CLAUDE.md", "core/CLAUDE.md"])
    git_checkout(work / "libs/thing", commit=["shadowed/CLAUDE.md"])
    git_checkout(work / "Adhoc", commit=["CLAUDE.md"])


def test_a_stopped_env_lists_its_declared_repos_and_launch_folder(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, manifest={"cwd": "DA/docs", "repos": _EXTRAS})
    _checkouts(config, metadata_store)

    assert _list(svc) == (
        ["DA", "DA/docs", "lib/vendor", "libs/thing", "libs/thing/core", "Adhoc"],
        "DA/docs",
    )


@pytest.mark.parametrize(
    ("manifest", "recovery"),
    [
        (None, False),  # no config.yaml: the next start drops the default one in
        ({"repos": 7}, False),  # invalid
        ({"repos": [{"url": "https://gitlab.com/o/r", "path": "r", "shared": True}]}, False),
        ({"cwd": "DA/docs", "repos": _EXTRAS}, True),
    ],
    ids=["absent", "invalid", "unmountable-shared-repo", "recovery"],
)
def test_a_stopped_env_without_a_usable_config_lists_the_primary_alone(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    manifest: dict[str, Any] | None,
    recovery: bool,
) -> None:
    svc = _service(config, settings, metadata_store, manifest=manifest)
    if recovery:
        metadata_store.set_mode(ENV_ID, EnvMode.recovery, "refused")
    _checkouts(config, metadata_store)

    assert _list(svc) == (["DA", "DA/docs", "Adhoc"], "DA")


def test_the_launch_folder_defaults_to_the_primary_repo_dir(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, manifest={"repos": _EXTRAS[:1]})
    _checkouts(config, metadata_store)

    assert _list(svc) == (["DA", "DA/docs", "lib/vendor", "Adhoc"], "DA")


def test_an_env_with_no_checkout_yet_answers_the_empty_list(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store, op=EnvOp.create)
    shutil.rmtree(_work(metadata_store), ignore_errors=True)

    assert _list(svc) == ([], "DA")


def test_a_running_env_lists_its_pod_as_composed_whatever_config_yaml_says_now(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(
        config,
        settings,
        metadata_store,
        manifest={
            "cwd": "DA",
            "repos": [{"url": "https://github.com/o/added", "path": "lib/added"}],
        },
        composed={"cwd": "lib/vendor", "repos": _EXTRAS},
    )
    _checkouts(config, metadata_store)

    assert _list(svc) == (
        ["DA", "DA/docs", "lib/vendor", "libs/thing", "libs/thing/core", "Adhoc"],
        "lib/vendor",
    )


@pytest.mark.parametrize(
    "env_json", [None, "{}", "not json"], ids=["no-config-map", "missing-keys", "unparseable"]
)
def test_a_running_env_whose_composed_configuration_does_not_read_answers_as_a_stopped_one(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    env_json: str | None,
) -> None:
    core = FakeCoreV1()
    svc = _service(
        config,
        settings,
        metadata_store,
        manifest={"repos": [{"url": "https://github.com/o/added", "path": "lib/added"}]},
        composed={"cwd": "lib/vendor", "repos": _EXTRAS},
        core=core,
    )
    name = naming.env_config_map_name(ENV_ID)
    if env_json is None:
        del core.config_maps[name]
    else:
        core.config_maps[name]["data"]["env.json"] = env_json
    _checkouts(config, metadata_store)

    assert _list(svc) == (["DA", "DA/docs", "lib/added", "Adhoc"], "DA")


def test_an_unknown_env_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    svc = _service(config, settings, metadata_store)
    with pytest.raises(ProblemException) as exc:
        asyncio.run(svc.list("does-not-exist-000000"))
    assert exc.value.problem.status == 404


def test_the_list_is_read_live_on_every_call(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """A commit shows on the next read, and so does a ``CLAUDE.md`` staged while ``HEAD`` stays
    put — a change the worker's per-HEAD cache does not see."""
    svc = _service(config, settings, metadata_store)
    repo = _work(metadata_store) / "DA"
    git_checkout(repo, commit=["CLAUDE.md"])
    assert _list(svc) == (["DA"], "DA")

    git_checkout(repo, commit=["docs/CLAUDE.md"])
    assert _list(svc) == (["DA", "DA/docs"], "DA")

    git_checkout(repo, stage=["staged/CLAUDE.md"])
    assert _list(svc) == (["DA", "DA/docs", "DA/staged"], "DA")
