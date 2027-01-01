"""The env file surface (slice 245): read, list, find, write and delete under an env's ``/work``,
straight off the share — a stopped env, or one with no pod at all, answers like a running one."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath

import pytest

from kubecoder_contracts import EnvMode, ProblemType
from kubecoder_controller import file_service
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.env_gate import EnvGate, JobKind
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.file_service import MAX_FILE_BYTES, FileService
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.live import LiveCache, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.pod_paths import Kind, PodView
from kubecoder_controller.storage import StorageManager

from .conftest import make_store, storage_aligned_config, write_env

ENV_ID = "kubecoderapp-kubecoder-abc123"
REPO = "KubeCoderApp/KubeCoder"
SPECS_URL = "https://github.com/pvginkel/KubeCoderSpecs.git"
MANIFEST = {"repos": [{"url": SPECS_URL, "path": "KubeCoderSpecs", "shared": True}]}
HOME_UID = 4242


@pytest.fixture
def storage(config: ControllerConfig, metadata_store: MetadataStore) -> StorageManager:
    return StorageManager(storage_aligned_config(config, metadata_store.root))


@pytest.fixture
def files_config(config: ControllerConfig, metadata_store: MetadataStore) -> ControllerConfig:
    aligned = storage_aligned_config(config, metadata_store.root)
    storage = aligned.storage.model_copy(update={"home_uid": HOME_UID})
    return aligned.model_copy(update={"storage": storage})


@pytest.fixture(autouse=True)
def chowned(monkeypatch: pytest.MonkeyPatch) -> dict[int, tuple[int, int]]:
    """Every ``fchown`` a call makes, by the inode it was made on — recorded, not applied, so a
    write to :data:`HOME_UID` runs without root."""
    calls: dict[int, tuple[int, int]] = {}

    def record(fd: int, uid: int, gid: int) -> None:
        calls[os.fstat(fd).st_ino] = (uid, gid)

    monkeypatch.setattr(os, "fchown", record)
    return calls


@pytest.fixture
def gate() -> EnvGate:
    return EnvGate()


@pytest.fixture
def service(
    config: ControllerConfig,
    files_config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    storage: StorageManager,
    gate: EnvGate,
) -> FileService:
    write_env(metadata_store, ENV_ID, REPO, manifest=MANIFEST)
    store = make_store(config, settings, metadata_store, LiveCache(), WorkerStatusCache())
    return FileService(files_config, metadata_store, store, storage, gate.file_op)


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


# --- write ------------------------------------------------------------------------------------


def _snapshot(root: Path) -> dict[str, object]:
    """Everything under ``root``, links unfollowed: what a refused write must leave as it was."""
    found: dict[str, object] = {}
    for entry in sorted(root.rglob("*")):
        st = entry.lstat()
        key = str(entry.relative_to(root))
        if stat.S_ISLNK(st.st_mode):
            found[key] = ("link", os.readlink(entry))
        elif stat.S_ISREG(st.st_mode):
            found[key] = ("file", entry.read_bytes(), stat.S_IMODE(st.st_mode))
        else:
            found[key] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode))
    return found


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_write_overwrites_in_place_keeping_the_mode(
    service: FileService, work: Path, chowned: dict[int, tuple[int, int]]
) -> None:
    target = _write(work / "KubeCoder" / "decision.md", "the asks")
    target.chmod(0o640)
    sha = service.write(ENV_ID, "/work/KubeCoder/decision.md", b"the answers", None)
    assert sha == _sha(b"the answers")
    assert target.read_bytes() == b"the answers"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert chowned == {target.stat().st_ino: (HOME_UID, HOME_UID)}
    assert sorted(p.name for p in target.parent.iterdir()) == [".kubecoder", "decision.md"]


def test_write_creates_the_file_and_its_missing_parents_owned_by_the_home_uid(
    service: FileService, work: Path, chowned: dict[int, tuple[int, int]]
) -> None:
    sha = service.write(ENV_ID, "/work/KubeCoder/docs/designs/survey.md", b"# survey", None)
    assert sha == _sha(b"# survey")
    docs = work / "KubeCoder" / "docs"
    created = [docs, docs / "designs", docs / "designs" / "survey.md"]
    assert created[-1].read_bytes() == b"# survey"
    assert [stat.S_IMODE(p.stat().st_mode) for p in created] == [0o755, 0o755, 0o644]
    # What existed before keeps its owner; what the write made is the home uid's.
    assert chowned == {p.stat().st_ino: (HOME_UID, HOME_UID) for p in created}


def test_write_inside_a_shared_repo_writes_the_shared_clone(
    service: FileService, work: Path, specs: Path
) -> None:
    shadowed = _write(work / "KubeCoderSpecs" / "refinement.md", "shadowed")
    _write(specs / "refinement.md", "asks")
    service.write(ENV_ID, "/work/KubeCoderSpecs/refinement.md", b"answers", None)
    service.write(ENV_ID, "/work/KubeCoderSpecs/slices/245/notes.md", b"notes", None)
    assert (specs / "refinement.md").read_bytes() == b"answers"
    assert (specs / "slices" / "245" / "notes.md").read_bytes() == b"notes"
    assert shadowed.read_bytes() == b"shadowed"
    assert not (work / "KubeCoderSpecs" / "slices").exists()


def test_write_through_a_link_writes_its_target_and_keeps_the_link(
    service: FileService, work: Path, specs: Path
) -> None:
    _write(specs / "plan.md", "v1")
    link = work / "KubeCoder" / "plan.md"
    os.symlink("../KubeCoderSpecs/plan.md", link)
    service.write(ENV_ID, "/work/KubeCoder/plan.md", b"v2", None)
    assert (specs / "plan.md").read_bytes() == b"v2"
    assert os.readlink(link) == "../KubeCoderSpecs/plan.md"


def test_an_expected_hash_guards_the_overwrite(service: FileService, work: Path) -> None:
    target = _write(work / "KubeCoder" / "decision.md", "v1")
    read = service.read(ENV_ID, "/work/KubeCoder/decision.md")
    assert service.write(ENV_ID, "/work/KubeCoder/decision.md", b"v2", read.sha256) == _sha(b"v2")
    # The file moved on since that read: a conflict, and nothing is written.
    refusal = _refused(
        lambda: service.write(ENV_ID, "/work/KubeCoder/decision.md", b"v3", read.sha256),
        409,
        ProblemType.conflict,
    )
    assert "expected" in refusal.problem.title
    assert target.read_bytes() == b"v2"


def test_refused_writes_leave_the_tree_exactly_as_it_was(
    service: FileService, metadata_store: MetadataStore, work: Path
) -> None:
    _write(work / "KubeCoder" / "notes.md", "notes")
    (work / "KubeCoder" / "docs").mkdir()
    os.symlink("/etc", work / "KubeCoder" / "escape")
    os.mkfifo(work / "KubeCoder" / "pipe")
    cases: list[tuple[str, bytes, str | None, int, ProblemType]] = [
        (
            "/work/KubeCoder/new/big.bin",
            b"x" * (MAX_FILE_BYTES + 1),
            None,
            413,
            ProblemType.file_too_large,
        ),
        ("/etc/new/passwd", b"x", None, 403, ProblemType.path_outside_work),
        ("/work/../state/new/x", b"x", None, 403, ProblemType.path_outside_work),
        ("/work/KubeCoder/escape/new/x", b"x", None, 403, ProblemType.path_outside_work),
        ("/work/KubeCoder/docs", b"x", None, 409, ProblemType.not_a_file),
        ("/work/KubeCoder/pipe", b"x", None, 409, ProblemType.not_a_file),
        ("/work/KubeCoder/notes.md", b"x", _sha(b"other"), 409, ProblemType.conflict),
        ("/work/KubeCoder/new/x.md", b"x", _sha(b"x"), 409, ProblemType.conflict),
        ("/work/KubeCoder/notes.md/new/x", b"x", None, 409, ProblemType.not_a_directory),
        # The shared repo's clone does not exist yet: its folder is never created.
        ("/work/KubeCoderSpecs/new/x.md", b"x", None, 409, ProblemType.conflict),
    ]
    before = _snapshot(metadata_store.root)
    for path, data, expected, status, slug in cases:
        _refused(lambda p=path, d=data, e=expected: service.write(ENV_ID, p, d, e), status, slug)
        assert _snapshot(metadata_store.root) == before, path


def _declare(work: Path, repos: list[dict[str, object]]) -> None:
    _write(work / "KubeCoder" / ".kubecoder" / "config.yaml", json.dumps({"repos": repos}))


def test_a_write_never_creates_a_declared_repos_checkout(
    service: FileService, metadata_store: MetadataStore, work: Path
) -> None:
    _declare(
        work,
        [
            {"url": SPECS_URL, "path": "KubeCoderSpecs", "shared": True},
            {"url": "https://github.com/pvginkel/Lib.git", "path": "libs/lib"},
        ],
    )
    before = _snapshot(metadata_store.root)
    for path in (
        "/work/libs/lib/README.md",  # creates libs/ and libs/lib/
        "/work/libs/lib",  # a file where the checkout goes
        "/work/KubeCoderSpecs/notes.md",  # the shared clone, which is the mount's own root
    ):
        refusal = _refused(
            lambda p=path: service.write(ENV_ID, p, b"x", None), 409, ProblemType.conflict
        )
        assert "not cloned yet" in refusal.problem.title
        assert _snapshot(metadata_store.root) == before, path
    # Above a checkout is free, and so is inside one bring-up has cloned.
    service.write(ENV_ID, "/work/libs/NOTES.md", b"x", None)
    (work / "libs" / "lib" / ".git").mkdir(parents=True)
    service.write(ENV_ID, "/work/libs/lib/README.md", b"x", None)
    assert (work / "libs" / "lib" / "README.md").read_bytes() == b"x"


def test_a_write_never_creates_the_primary_checkout(
    service: FileService, metadata_store: MetadataStore
) -> None:
    # An env with no work tree at all: its primary checkout is where bring-up clones first.
    write_env(metadata_store, "pvginkel-other-abc123", "pvginkel/Other")
    before = _snapshot(metadata_store.root)
    refusal = _refused(
        lambda: service.write("pvginkel-other-abc123", "/work/Other/x.md", b"x", None),
        409,
        ProblemType.conflict,
    )
    assert "/work/Other" in refusal.problem.title
    assert _snapshot(metadata_store.root) == before


def test_a_recovery_env_writes_under_a_shared_path_into_its_own_folder(
    service: FileService, metadata_store: MetadataStore, work: Path
) -> None:
    # Its pod mounts no shared repo, and the shared clone lands elsewhere: nothing to protect. A
    # per-env repo's checkout still is.
    _declare(
        work,
        [
            {"url": SPECS_URL, "path": "KubeCoderSpecs", "shared": True},
            {"url": "https://github.com/pvginkel/Lib.git", "path": "libs/lib"},
        ],
    )
    metadata_store.set_mode(ENV_ID, EnvMode.recovery, "refused")
    service.write(ENV_ID, "/work/KubeCoderSpecs/notes.md", b"x", None)
    assert (work / "KubeCoderSpecs" / "notes.md").read_bytes() == b"x"
    _refused(
        lambda: service.write(ENV_ID, "/work/libs/lib/x.md", b"x", None),
        409,
        ProblemType.conflict,
    )


@pytest.mark.parametrize("existing", [True, False])
def test_a_write_racing_a_swapped_in_link_stays_inside(
    service: FileService,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
) -> None:
    # The pod swaps the parent directory for a link out of /work between the check and the use —
    # an overwrite's parent open, a create's directory walk: the write fails rather than landing
    # there.
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = work / "KubeCoder" / "docs"
    if existing:
        _write(parent / "x.md", "x")
    else:
        parent.mkdir()

    def swap() -> None:
        for entry in parent.iterdir():
            entry.unlink()
        parent.rmdir()
        os.symlink(outside, parent)

    real_open, real_absent = PodView.open, PodView.absent_dirs

    def swap_then_open(view: PodView, path: PurePosixPath, flags: int) -> int:
        if path == PurePosixPath("/work/KubeCoder/docs"):
            swap()
        return real_open(view, path, flags)

    def absent_then_swap(view: PodView, directory: PurePosixPath) -> list[PurePosixPath]:
        absent = real_absent(view, directory)
        swap()
        return absent

    monkeypatch.setattr(PodView, "open", swap_then_open)
    monkeypatch.setattr(PodView, "absent_dirs", absent_then_swap)
    refusal = _refused(
        lambda: service.write(ENV_ID, "/work/KubeCoder/docs/x.md", b"new", None),
        409,
        ProblemType.conflict,
    )
    assert "changed" in refusal.problem.title
    assert list(outside.iterdir()) == []


# --- delete -----------------------------------------------------------------------------------


def test_delete_removes_the_file(service: FileService, work: Path, specs: Path) -> None:
    target = _write(work / "KubeCoder" / "scratch.md", "x")
    shared = _write(specs / "scratch.md", "x")
    service.delete(ENV_ID, "/work/KubeCoder/scratch.md")
    service.delete(ENV_ID, "/work/KubeCoderSpecs/scratch.md")
    assert not target.exists() and not shared.exists()


def test_delete_removes_a_link_itself_never_its_target(
    service: FileService, work: Path, specs: Path
) -> None:
    target = _write(specs / "plan.md", "the plan")
    os.symlink("../KubeCoderSpecs/plan.md", work / "KubeCoder" / "plan.md")
    os.symlink("/etc/passwd", work / "KubeCoder" / "escape")
    os.symlink("nowhere", work / "KubeCoder" / "dangling")
    for name in ("plan.md", "escape", "dangling"):
        service.delete(ENV_ID, f"/work/KubeCoder/{name}")
        assert not os.path.lexists(work / "KubeCoder" / name)
    assert target.read_bytes() == b"the plan"


def test_delete_refusals(
    service: FileService, metadata_store: MetadataStore, work: Path, specs: Path
) -> None:
    _write(work / "KubeCoder" / "docs" / "kept.md", "x")
    os.symlink("/etc", work / "KubeCoder" / "escape")
    before = _snapshot(metadata_store.root)
    cases = [
        ("/work/KubeCoder/docs", 409, ProblemType.not_a_file),
        ("/work/KubeCoderSpecs", 409, ProblemType.not_a_file),
        ("/work", 409, ProblemType.not_a_file),
        ("/work/KubeCoder/nope.md", 404, ProblemType.not_found),
        ("/etc/passwd", 403, ProblemType.path_outside_work),
        ("/work/../metadata.json", 403, ProblemType.path_outside_work),
        ("/work/KubeCoder/escape/passwd", 403, ProblemType.path_outside_work),
    ]
    for path, status, slug in cases:
        _refused(lambda p=path: service.delete(ENV_ID, p), status, slug)
    assert _snapshot(metadata_store.root) == before


# --- the controller's own work on the tree ----------------------------------------------------


def test_writes_and_deletes_are_refused_while_a_bring_up_or_teardown_is_outstanding(
    service: FileService, metadata_store: MetadataStore, work: Path, gate: EnvGate
) -> None:
    _write(work / "KubeCoder" / "notes.md", "notes")
    before = _snapshot(metadata_store.root)

    def refused() -> None:
        for call in (
            lambda: service.write(ENV_ID, "/work/KubeCoder/new/x.md", b"x", None),
            lambda: service.delete(ENV_ID, "/work/KubeCoder/notes.md"),
        ):
            refusal = _refused(call, 409, ProblemType.conflict)
            assert "building or removing" in refusal.problem.title
        assert _snapshot(metadata_store.root) == before
        # Reads are unaffected.
        assert service.read(ENV_ID, "/work/KubeCoder/notes.md").data == b"notes"

    gate.submitted(ENV_ID, 2)  # a bring-up queued, and a teardown behind it
    refused()
    with gate.job(ENV_ID, JobKind.bringup):
        refused()
    with gate.job(ENV_ID, JobKind.teardown):
        refused()
    service.write(ENV_ID, "/work/KubeCoder/new/x.md", b"x", None)
    service.delete(ENV_ID, "/work/KubeCoder/notes.md")


def test_writes_and_deletes_are_refused_for_a_deleting_env(
    service: FileService, metadata_store: MetadataStore, work: Path
) -> None:
    # The teardown may have failed and left nothing outstanding: the env reads `deleting` until it
    # is gone, and its tree stays out of reach until then.
    _write(work / "KubeCoder" / "notes.md", "notes")
    metadata_store.set_op(ENV_ID, EnvOp.delete)
    for call in (
        lambda: service.write(ENV_ID, "/work/KubeCoder/notes.md", b"x", None),
        lambda: service.delete(ENV_ID, "/work/KubeCoder/notes.md"),
    ):
        refusal = _refused(call, 409, ProblemType.conflict)
        assert "being deleted" in refusal.problem.title
    assert service.read(ENV_ID, "/work/KubeCoder/notes.md").data == b"notes"


def test_an_unknown_env_is_not_found_on_write_and_delete(service: FileService) -> None:
    ghost = "pvginkel-ghost-000000"
    _refused(lambda: service.write(ghost, "/work/x", b"x", None), 404, ProblemType.not_found)
    _refused(lambda: service.delete(ghost, "/work/x"), 404, ProblemType.not_found)


def test_a_bring_up_scheduled_during_a_write_waits_for_it(
    service: FileService, work: Path, gate: EnvGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    replacing = threading.Event()
    release = threading.Event()
    order: list[str] = []
    real_replace = FileService._replace

    def slow_replace(parent: int, name: str, data: bytes, mode: int, owner: int) -> None:
        replacing.set()
        release.wait(timeout=5)
        real_replace(parent, name, data, mode, owner)
        order.append("written")

    monkeypatch.setattr(FileService, "_replace", staticmethod(slow_replace))

    def bring_up() -> None:
        with gate.job(ENV_ID, JobKind.bringup):
            order.append("bring-up")

    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(service.write, ENV_ID, "/work/KubeCoder/x.md", b"x", None)
        assert replacing.wait(timeout=5)
        gate.submitted(ENV_ID)
        job = pool.submit(bring_up)
        # A second write is refused now that a bring-up is outstanding; the first one finishes.
        _refused(
            lambda: service.write(ENV_ID, "/work/KubeCoder/y.md", b"y", None),
            409,
            ProblemType.conflict,
        )
        assert not job.done()
        release.set()
        writing.result(timeout=5)
        job.result(timeout=5)
    assert order == ["written", "bring-up"]
    assert (work / "KubeCoder" / "x.md").read_bytes() == b"x"


# --- one path, one call at a time -------------------------------------------------------------


def test_two_writes_against_one_read_land_one_and_refuse_the_other(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _write(work / "KubeCoder" / "decision.md", "v1")
    read = service.read(ENV_ID, "/work/KubeCoder/decision.md")
    replacing = threading.Event()
    release = threading.Event()
    second_checking = threading.Event()
    real_replace = FileService._replace
    real_overwritable = FileService._overwritable

    def slow_replace(parent: int, name: str, data: bytes, mode: int, owner: int) -> None:
        replacing.set()
        release.wait(timeout=5)
        real_replace(parent, name, data, mode, owner)

    def overwritable(
        self: FileService, view: PodView, pod_path: PurePosixPath, path: str, expected: str | None
    ) -> int:
        if replacing.is_set():
            second_checking.set()
        return real_overwritable(self, view, pod_path, path, expected)

    monkeypatch.setattr(FileService, "_replace", staticmethod(slow_replace))
    monkeypatch.setattr(FileService, "_overwritable", overwritable)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.write, ENV_ID, "/work/KubeCoder/decision.md", b"A", read.sha256)
        assert replacing.wait(timeout=5)
        second = pool.submit(
            service.write, ENV_ID, "/work/KubeCoder/decision.md", b"B", read.sha256
        )
        # The second write's hash check waits for the first one's rename.
        assert not second_checking.wait(timeout=0.3)
        release.set()
        assert first.result(timeout=5) == _sha(b"A")
        refusal = _refused(lambda: second.result(timeout=5), 409, ProblemType.conflict)
    assert "expected" in refusal.problem.title
    assert target.read_bytes() == b"A"


def test_a_write_waiting_on_a_delete_finds_no_file_to_match(
    service: FileService, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _write(work / "KubeCoder" / "decision.md", "v1")
    read = service.read(ENV_ID, "/work/KubeCoder/decision.md")
    unlinking = threading.Event()
    release = threading.Event()
    real_unlink = os.unlink

    def slow_unlink(path: str, *, dir_fd: int | None = None) -> None:
        unlinking.set()
        release.wait(timeout=5)
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", slow_unlink)
    with ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(service.delete, ENV_ID, "/work/KubeCoder/decision.md")
        assert unlinking.wait(timeout=5)
        writing = pool.submit(
            service.write, ENV_ID, "/work/KubeCoder/decision.md", b"v2", read.sha256
        )
        assert not wait([writing], timeout=0.3).done
        release.set()
        deleting.result(timeout=5)
        # Resolved again under the hold, the path is gone: no file to match, nothing written.
        refusal = _refused(lambda: writing.result(timeout=5), 409, ProblemType.conflict)
    assert "does not exist" in refusal.problem.title
    assert not target.exists()
