"""The env file surface's reads (slice 245): read, list and find under an env's ``/work``, straight
off the share — a stopped env, or one with no pod at all, answers like a running one."""

from __future__ import annotations

import hashlib
import os
import socket
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import pytest

from kubecoder_contracts import EnvMode, ProblemType
from kubecoder_controller import file_service
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.file_service import MAX_FILE_BYTES, FileService
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.live import LiveCache, WorkerStatusCache
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.pod_paths import Kind, PodView
from kubecoder_controller.storage import StorageManager

from .conftest import make_store, storage_aligned_config, write_env

ENV_ID = "pvginkel-kubecoder-abc123"
REPO = "pvginkel/KubeCoder"
SPECS_URL = "https://github.com/pvginkel/KubeCoderSpecs.git"
MANIFEST = {"repos": [{"url": SPECS_URL, "path": "KubeCoderSpecs", "shared": True}]}


@pytest.fixture
def storage(config: ControllerConfig, metadata_store: MetadataStore) -> StorageManager:
    return StorageManager(storage_aligned_config(config, metadata_store.root))


@pytest.fixture
def service(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    storage: StorageManager,
) -> FileService:
    write_env(metadata_store, ENV_ID, REPO, manifest=MANIFEST)
    store = make_store(config, settings, metadata_store, LiveCache(), WorkerStatusCache())
    return FileService(
        storage_aligned_config(config, metadata_store.root), metadata_store, store, storage
    )


@pytest.fixture
def work(storage: StorageManager) -> Path:
    return storage.work_dir(ENV_ID)


@pytest.fixture
def specs(storage: StorageManager) -> Path:
    clone = storage.shared_repo_dir(ENV_ID, repo_slug(SPECS_URL, "github.com"))
    clone.mkdir(parents=True)
    return clone


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    return path


def _refused(call: Callable[[], object], status: int, slug: ProblemType) -> ProblemException:
    with pytest.raises(ProblemException) as raised:
        call()
    assert (raised.value.problem.status, raised.value.problem.type) == (status, str(slug))
    return raised.value


# --- read -------------------------------------------------------------------------------------


def test_read_returns_the_bytes_and_their_sha256(service: FileService, work: Path) -> None:
    data = bytes(range(256)) * 3
    _write(work / "KubeCoder" / "attachment.bin", data)
    content = service.read(ENV_ID, "/work/KubeCoder/attachment.bin")
    assert content.data == data
    assert content.sha256 == hashlib.sha256(data).hexdigest()


def test_read_inside_a_shared_repo_reads_the_shared_clone(
    service: FileService, work: Path, specs: Path
) -> None:
    _write(work / "KubeCoderSpecs" / "refinement.md", "shadowed")
    _write(specs / "refinement.md", "# the document an agent registered")
    content = service.read(ENV_ID, "/work/KubeCoderSpecs/refinement.md")
    assert content.data == b"# the document an agent registered"


def test_read_of_a_recovery_env_reads_the_per_env_folder(
    service: FileService, metadata_store: MetadataStore, work: Path, specs: Path
) -> None:
    metadata_store.set_mode(ENV_ID, EnvMode.recovery, "refused")
    _write(work / "KubeCoderSpecs" / "refinement.md", "per-env")
    _write(specs / "refinement.md", "shared")
    assert service.read(ENV_ID, "/work/KubeCoderSpecs/refinement.md").data == b"per-env"


def test_read_follows_a_link(service: FileService, work: Path, specs: Path) -> None:
    _write(specs / "plan.md", "the plan")
    (work / "KubeCoder").mkdir(parents=True, exist_ok=True)
    os.symlink("../KubeCoderSpecs/plan.md", work / "KubeCoder" / "plan.md")
    assert service.read(ENV_ID, "/work/KubeCoder/plan.md").data == b"the plan"


def test_read_refusals(service: FileService, work: Path) -> None:
    _write(work / "KubeCoder" / "notes.md", "x")
    os.symlink("/etc/passwd", work / "KubeCoder" / "escape")
    os.mkfifo(work / "KubeCoder" / "pipe")
    _refused(lambda: service.read(ENV_ID, "/work/KubeCoder/nope"), 404, ProblemType.not_found)
    _refused(lambda: service.read(ENV_ID, "/work/KubeCoder"), 409, ProblemType.not_a_file)
    _refused(lambda: service.read(ENV_ID, "/work"), 409, ProblemType.not_a_file)
    # A FIFO is refused, not waited on.
    _refused(lambda: service.read(ENV_ID, "/work/KubeCoder/pipe"), 409, ProblemType.not_a_file)
    _refused(
        lambda: service.read(ENV_ID, "/work/KubeCoder/escape"), 403, ProblemType.path_outside_work
    )
    _refused(lambda: service.read(ENV_ID, "/etc/passwd"), 403, ProblemType.path_outside_work)
    _refused(lambda: service.read(ENV_ID, "KubeCoder/notes.md"), 403, ProblemType.path_outside_work)


def test_read_refuses_a_socket_as_not_a_file(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (work / "KubeCoder").mkdir(parents=True, exist_ok=True)
    # Bound by a relative name: the absolute path can outrun AF_UNIX's 108-byte limit.
    monkeypatch.chdir(work / "KubeCoder")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("daemon.ipc")
        _refused(
            lambda: service.read(ENV_ID, "/work/KubeCoder/daemon.ipc"),
            409,
            ProblemType.not_a_file,
        )


@pytest.mark.parametrize(
    "path",
    [
        "/work/../state/runtime-state.json",
        "/work/../metadata.json",
        "/work/../sidecars",
        "/work/../../../system/home/.claude.json",
        "/work/../../other-env/work/x",
    ],
)
def test_the_rest_of_the_env_folder_is_unaddressable(
    service: FileService, storage: StorageManager, path: str
) -> None:
    _write(storage.env_dir(ENV_ID) / "state" / "runtime-state.json", "{}")
    _refused(lambda: service.read(ENV_ID, path), 403, ProblemType.path_outside_work)


def test_a_link_loop_is_a_conflict(service: FileService, work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    os.symlink("loop", work / "loop")
    refusal = _refused(lambda: service.read(ENV_ID, "/work/loop"), 409, ProblemType.conflict)
    assert "symbolic links" in refusal.problem.title


def test_a_file_at_the_cap_reads_and_one_byte_more_is_too_large(
    service: FileService, work: Path
) -> None:
    at_cap = _write(work / "at-cap.bin", b"")
    os.truncate(at_cap, MAX_FILE_BYTES)
    assert len(service.read(ENV_ID, "/work/at-cap.bin").data) == MAX_FILE_BYTES
    over = _write(work / "over.bin", b"")
    os.truncate(over, MAX_FILE_BYTES + 1)
    refusal = _refused(
        lambda: service.read(ENV_ID, "/work/over.bin"), 413, ProblemType.file_too_large
    )
    assert refusal.problem.model_dump()["maxBytes"] == 16 * 1024 * 1024


def test_the_cap_holds_over_what_is_read_when_the_file_grows(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The size the open saw is stale: a running pod appended past the cap before the read.
    _write(work / "growing.log", b"x" * 64)
    monkeypatch.setattr(file_service, "MAX_FILE_BYTES", 16)
    real_fstat = os.fstat

    def stale_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, *st[1:6], 8, *st[7:]))

    monkeypatch.setattr(file_service.os, "fstat", stale_fstat)
    _refused(lambda: service.read(ENV_ID, "/work/growing.log"), 413, ProblemType.file_too_large)


# --- the env ----------------------------------------------------------------------------------


def test_an_unknown_env_is_not_found(service: FileService) -> None:
    refusal = _refused(
        lambda: service.read("pvginkel-ghost-000000", "/work/x"), 404, ProblemType.not_found
    )
    assert "pvginkel-ghost-000000" in refusal.problem.title


def test_an_env_whose_record_faults_is_unreadable_not_absent(
    service: FileService, metadata_store: MetadataStore
) -> None:
    path = metadata_store.metadata_path(ENV_ID)
    path.unlink()
    path.mkdir()  # still there, and its read faults
    _refused(lambda: service.read(ENV_ID, "/work/x"), 503, ProblemType.environment_unreadable)


def test_an_invalid_manifest_refuses_every_read(service: FileService, work: Path) -> None:
    _write(work / "KubeCoder" / ".kubecoder" / "config.yaml", "repos: [unclosed")
    for call in (
        lambda: service.read(ENV_ID, "/work/KubeCoder/.kubecoder/config.yaml"),
        lambda: service.list_directory(ENV_ID, "/work", 0, 100),
        lambda: service.find(ENV_ID, "/work/**", 0, 50),
    ):
        refusal = _refused(call, 409, ProblemType.conflict)
        assert "manifest" in refusal.problem.title


# --- list -------------------------------------------------------------------------------------


def test_list_puts_directories_first_in_case_insensitive_order(
    service: FileService, work: Path, specs: Path
) -> None:
    for name in ("b.md", "A.md", "c.md"):
        _write(work / "KubeCoder" / name, "x")
    for name in ("src", "Docs"):
        (work / "KubeCoder" / name).mkdir()
    os.symlink("/work/KubeCoderSpecs", work / "KubeCoder" / "specs-link")
    os.symlink("nowhere", work / "KubeCoder" / "dangling")
    listing = service.list_directory(ENV_ID, "/work/KubeCoder/", 0, 100)
    assert [(e.path, e.is_directory) for e in listing.files] == [
        ("/work/KubeCoder/.kubecoder/", True),
        ("/work/KubeCoder/Docs/", True),
        ("/work/KubeCoder/specs-link/", True),
        ("/work/KubeCoder/src/", True),
        ("/work/KubeCoder/A.md", False),
        ("/work/KubeCoder/b.md", False),
        ("/work/KubeCoder/c.md", False),
        ("/work/KubeCoder/dangling", False),
    ]
    assert (listing.total_count, listing.limit_hit) == (8, False)


def test_list_pages(service: FileService, work: Path) -> None:
    for i in range(5):
        _write(work / "many" / f"f{i}.txt", "x")
    page = service.list_directory(ENV_ID, "/work/many", 1, 2)
    assert [e.path for e in page.files] == ["/work/many/f1.txt", "/work/many/f2.txt"]
    assert (page.total_count, page.limit_hit) == (5, True)
    last = service.list_directory(ENV_ID, "/work/many", 3, 2)
    assert (len(last.files), last.limit_hit) == (2, False)
    assert service.list_directory(ENV_ID, "/work/many", 10, 2).files == []


def test_list_shows_the_shared_mount_point_and_its_clone(
    service: FileService, work: Path, specs: Path
) -> None:
    work.mkdir(parents=True, exist_ok=True)
    _write(specs / "slices" / "plan.md", "x")
    root = service.list_directory(ENV_ID, "/work", 0, 100)
    assert "/work/KubeCoderSpecs/" in [e.path for e in root.files]
    inside = service.list_directory(ENV_ID, "/work/KubeCoderSpecs", 0, 100)
    assert [e.path for e in inside.files] == ["/work/KubeCoderSpecs/slices/"]


def test_list_through_a_link_names_entries_by_the_resolved_path(
    service: FileService, work: Path, specs: Path
) -> None:
    _write(specs / "plan.md", "x")
    work.mkdir(parents=True, exist_ok=True)
    os.symlink("KubeCoderSpecs", work / "specs")
    listing = service.list_directory(ENV_ID, "/work/specs", 0, 100)
    assert [e.path for e in listing.files] == ["/work/KubeCoderSpecs/plan.md"]


def test_list_refusals(service: FileService, work: Path) -> None:
    _write(work / "notes.md", "x")
    _refused(
        lambda: service.list_directory(ENV_ID, "/work/notes.md", 0, 100),
        409,
        ProblemType.not_a_directory,
    )
    _refused(
        lambda: service.list_directory(ENV_ID, "/work/nope", 0, 100), 404, ProblemType.not_found
    )
    _refused(
        lambda: service.list_directory(ENV_ID, "/var/lib/kubecoder-worker", 0, 100),
        403,
        ProblemType.path_outside_work,
    )


# --- find -------------------------------------------------------------------------------------


def test_find_walks_the_pod_view_shared_mounts_included(
    service: FileService, work: Path, specs: Path
) -> None:
    _write(work / "KubeCoder" / "docs" / "a.md", "x")
    _write(work / "KubeCoder" / "docs" / "b.txt", "x")
    _write(work / "KubeCoderSpecs" / "shadowed.md", "hidden by the mount")
    _write(specs / "slices" / "245" / "plan.md", "x")
    result = service.find(ENV_ID, "/work/**/*.md", 0, 50)
    assert result.files == [
        "/work/KubeCoder/docs/a.md",
        "/work/KubeCoderSpecs/slices/245/plan.md",
    ]
    assert (result.total_count, result.limit_hit, result.skipped, result.truncated) == (
        2,
        False,
        0,
        False,
    )
    assert result.pattern == "/work/**/*.md"


def test_find_takes_the_alternatives_and_a_leading_globstar(
    service: FileService, work: Path
) -> None:
    for name in ("CLAUDE.md", "README.md", "other.md"):
        _write(work / "KubeCoder" / name, "x")
    result = service.find(ENV_ID, "**/{CLAUDE,README}.md", 0, 50)
    assert result.files == ["/work/KubeCoder/CLAUDE.md", "/work/KubeCoder/README.md"]


def test_find_matches_files_not_directories_and_lists_a_link_to_a_file(
    service: FileService, work: Path
) -> None:
    (work / "KubeCoder" / "dir.md").mkdir(parents=True)
    _write(work / "KubeCoder" / "real.md", "x")
    os.symlink("real.md", work / "KubeCoder" / "alias.md")
    result = service.find(ENV_ID, "/work/KubeCoder/*.md", 0, 50)
    assert result.files == ["/work/KubeCoder/alias.md", "/work/KubeCoder/real.md"]


def test_find_does_not_enter_a_directory_link_and_counts_it(
    service: FileService, work: Path, specs: Path
) -> None:
    _write(specs / "plan.md", "x")
    work.mkdir(parents=True, exist_ok=True)
    os.symlink("/work/KubeCoderSpecs", work / "specs-link")
    result = service.find(ENV_ID, "/work/**/plan.md", 0, 50)
    assert result.files == ["/work/KubeCoderSpecs/plan.md"]
    assert result.skipped == 1


def test_find_enters_only_directories_a_match_can_lie_under(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(work / "KubeCoder" / "docs" / "api" / "README.md", "x")
    _write(work / "KubeCoder" / "node_modules" / "pkg" / "README.md", "x")
    _write(work / "Other" / "docs" / "README.md", "x")
    entered: list[PurePosixPath] = []
    real_entries = PodView.entries

    def spy(self: PodView, directory: PurePosixPath) -> dict[str, Kind]:
        entered.append(directory)
        return real_entries(self, directory)

    monkeypatch.setattr(PodView, "entries", spy)
    result = service.find(ENV_ID, "/work/KubeCoder/docs/*/README.md", 0, 50)
    assert result.files == ["/work/KubeCoder/docs/api/README.md"]
    assert sorted(map(str, entered)) == [
        "/work",
        "/work/KubeCoder",
        "/work/KubeCoder/docs",
        "/work/KubeCoder/docs/api",
    ]


def test_find_pages_in_path_order(service: FileService, work: Path) -> None:
    for name in ("c", "a", "b", "d"):
        _write(work / name / "x.md", "x")
    result = service.find(ENV_ID, "/work/*/x.md", 1, 2)
    assert result.files == ["/work/b/x.md", "/work/c/x.md"]
    assert (result.total_count, result.limit_hit) == (4, True)


def test_find_stops_at_its_bound_and_says_so(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "b", "c"):
        _write(work / name / "deep" / "x.md", "x")
    monkeypatch.setattr(file_service, "FIND_ENTRY_BOUND", 3)
    result = service.find(ENV_ID, "/work/**/x.md", 0, 50)
    assert result.truncated is True
    # The three top-level directories were examined, and none was entered.
    assert result.skipped == 3
    assert result.files == []


@pytest.mark.parametrize(
    ("pattern", "fragment"),
    [
        ("/work/[ab]/*.md", "character class '['"),
        ("/work/a\\b", "backslash escape '\\'"),
        ("/work/{a,{b}}", "nested braces '{'"),
        ("/work/{a", "unbalanced '{'"),
    ],
)
def test_find_refuses_unsupported_glob_syntax_by_name(
    service: FileService, pattern: str, fragment: str
) -> None:
    refusal = _refused(
        lambda: service.find(ENV_ID, pattern, 0, 50), 422, ProblemType.validation_error
    )
    assert fragment in (refusal.problem.detail or "")


@pytest.mark.parametrize("pattern", ["/etc/*", "*.md", "/work", "/home/**"])
def test_find_refuses_a_pattern_that_can_match_nothing_under_work(
    service: FileService, pattern: str
) -> None:
    _refused(lambda: service.find(ENV_ID, pattern, 0, 50), 403, ProblemType.path_outside_work)
