"""An env's ``/work`` as its dev container sees it (slice 245): the mounts the translation derives
from the manifest the way pod composition does, link resolution in pod-path space, and the
no-follow open that holds when a running pod swaps the tree under a call."""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

import pytest

from kubecoder_contracts import EnvMode
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.manifest_reader import read_manifest
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.pod_paths import (
    Kind,
    LinkLoop,
    NotADirectory,
    OutsideWork,
    PathChanged,
    PathNotFound,
    PodView,
    SharedReposUnknown,
    pod_view,
)
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.storage import StorageManager

from .conftest import (
    SAMPLE_DEPLOYMENT_ID,
    fake_secret_catalog,
    storage_aligned_config,
    write_env,
)

ENV_ID = "kubecoderapp-kubecoder-abc123"
REPO = "KubeCoderApp/KubeCoder"
SPECS_URL = "https://github.com/pvginkel/KubeCoderSpecs.git"
INNER_URL = "https://github.com/pvginkel/Inner.git"
# A shared repo, a second one nested inside its mount, and a per-env extra.
SHARED_MANIFEST = {
    "cwd": "KubeCoder",
    "repos": [
        {"url": SPECS_URL, "path": "KubeCoderSpecs", "shared": True},
        {"url": INNER_URL, "path": "KubeCoderSpecs/inner", "shared": True},
        {"url": "https://github.com/pvginkel/Extra.git", "path": "Extra"},
    ],
}


@pytest.fixture
def aligned(config: ControllerConfig, metadata_store: MetadataStore) -> ControllerConfig:
    return storage_aligned_config(config, metadata_store.root)


@pytest.fixture
def storage(aligned: ControllerConfig) -> StorageManager:
    return StorageManager(aligned)


def _view(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    manifest: dict | None = SHARED_MANIFEST,
) -> PodView:
    write_env(metadata_store, ENV_ID, REPO, manifest=manifest)
    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    return pod_view(aligned, storage, ENV_ID, meta)


def _work(storage: StorageManager) -> Path:
    return storage.work_dir(ENV_ID)


def _clone(storage: StorageManager, url: str) -> Path:
    clone = storage.shared_repo_dir(ENV_ID, repo_slug(url, "github.com"))
    clone.mkdir(parents=True, exist_ok=True)
    return clone


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(view: PodView, path: str) -> str:
    resolved = view.resolve(path)
    fd = view.open(resolved.path, os.O_RDONLY)
    try:
        return os.read(fd, 1024).decode()
    finally:
        os.close(fd)


# --- the mounts -----------------------------------------------------------------------------


def test_work_is_the_env_work_folder(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "notes.md", "per-env")
    resolved = view.resolve("/work/KubeCoder/notes.md")
    assert resolved.path == PurePosixPath("/work/KubeCoder/notes.md")
    assert resolved.kind is Kind.FILE
    assert view.host_path(resolved.path) == _work(storage) / "KubeCoder" / "notes.md"
    assert _read(view, "/work/KubeCoder/notes.md") == "per-env"


def test_a_shared_repo_mount_shadows_the_per_env_folder_beneath_it(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoderSpecs" / "plan.md", "shadowed per-env copy")
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    assert _read(view, "/work/KubeCoderSpecs/plan.md") == "the shared clone"


def test_the_deepest_of_nested_shared_mounts_wins(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_clone(storage, SPECS_URL) / "inner" / "x.md", "shadowed by the inner mount")
    _write(_clone(storage, INNER_URL) / "x.md", "the inner clone")
    assert _read(view, "/work/KubeCoderSpecs/inner/x.md") == "the inner clone"
    assert view.host_path(PurePosixPath("/work/KubeCoderSpecs/inner/x.md")) == (
        _clone(storage, INNER_URL) / "x.md"
    )


def test_every_work_mount_of_the_composed_dev_container_maps_onto_its_volume(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    # The view and the pod read one derivation: each mount under /work that the composed dev
    # container carries maps, through the view, onto the share folder backing that mount's hostPath.
    view = _view(aligned, storage, metadata_store)
    manifest = read_manifest(_work(storage) / "KubeCoder" / ".kubecoder" / "config.yaml")
    composer = PodComposer(aligned, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    pod = composer.compose(
        ENV_ID,
        REPO,
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    ).pod
    host_paths = {
        volume["name"]: Path(volume["hostPath"]["path"])
        for volume in pod["spec"]["volumes"]
        if "hostPath" in volume
    }
    dev = {c["name"]: c for c in pod["spec"]["containers"]}["dev"]
    work_mounts = [m for m in dev["volumeMounts"] if m["mountPath"].startswith("/work")]
    assert sorted(m["mountPath"] for m in work_mounts) == [
        "/work",
        "/work/KubeCoderSpecs",
        "/work/KubeCoderSpecs/inner",
    ]
    host_root = Path(aligned.storage.zfs_host_path)
    for mount in work_mounts:
        on_share = view.host_path(PurePosixPath(mount["mountPath"]))
        assert on_share.relative_to(metadata_store.root) == host_paths[mount["name"]].relative_to(
            host_root
        )


def test_a_recovery_env_mounts_no_shared_repo(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, ENV_ID, REPO, manifest=SHARED_MANIFEST)
    meta = metadata_store.set_mode(ENV_ID, EnvMode.recovery, "the manifest was refused")
    view = pod_view(aligned, storage, ENV_ID, meta)
    _write(_work(storage) / "KubeCoderSpecs" / "plan.md", "per-env")
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    assert _read(view, "/work/KubeCoderSpecs/plan.md") == "per-env"


def test_a_recovery_env_ignores_an_invalid_manifest(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, ENV_ID, REPO, manifest=SHARED_MANIFEST)
    _write(_work(storage) / "KubeCoder" / ".kubecoder" / "config.yaml", "repos: [unclosed")
    meta = metadata_store.set_mode(ENV_ID, EnvMode.recovery, "the manifest was refused")
    view = pod_view(aligned, storage, ENV_ID, meta)
    assert view.resolve("/work/KubeCoder").kind is Kind.DIRECTORY


def test_an_absent_manifest_mounts_no_shared_repo(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store, manifest=None)
    _write(_work(storage) / "KubeCoderSpecs" / "plan.md", "per-env")
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    assert _read(view, "/work/KubeCoderSpecs/plan.md") == "per-env"


@pytest.mark.parametrize(
    "text",
    [
        "repos: [unclosed",
        # Parses, but declares a shared repo the pod could never mount.
        "repos:\n  - url: https://gitlab.com/x/y.git\n    path: y\n    shared: true\n",
    ],
)
def test_a_present_but_invalid_manifest_leaves_the_mounts_unknown(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore, text: str
) -> None:
    write_env(metadata_store, ENV_ID, REPO, manifest=SHARED_MANIFEST)
    _write(_work(storage) / "KubeCoder" / ".kubecoder" / "config.yaml", text)
    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    with pytest.raises(SharedReposUnknown):
        pod_view(aligned, storage, ENV_ID, meta)


def test_a_directory_that_exists_only_to_be_mounted_over_is_seen(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    # Nothing under work/ yet for `deep/nest/specs`: the container runtime makes those directories
    # to mount over, so the pod sees them, holding the mount and nothing else.
    view = _view(
        aligned,
        storage,
        metadata_store,
        manifest={"repos": [{"url": SPECS_URL, "path": "deep/nest/specs", "shared": True}]},
    )
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    assert view.resolve("/work/deep").kind is Kind.DIRECTORY
    assert view.entries(PurePosixPath("/work/deep")) == {"nest": Kind.DIRECTORY}
    assert "deep" in view.entries(PurePosixPath("/work"))
    assert _read(view, "/work/deep/nest/specs/plan.md") == "the shared clone"
    assert view.resolve("/work/deep/other").kind is Kind.MISSING


def test_a_mount_point_lists_as_a_directory_over_a_per_env_file_of_its_name(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoderSpecs", "a per-env file the mount hides")
    _write(_work(storage) / "notes.md", "x")
    entries = view.entries(PurePosixPath("/work"))
    assert entries["KubeCoderSpecs"] is Kind.DIRECTORY
    assert entries["notes.md"] is Kind.FILE


def test_entries_skip_a_name_that_is_not_text(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _work(storage).mkdir(parents=True, exist_ok=True)
    with open(os.path.join(bytes(_work(storage)), b"\xff.bin"), "wb"):
        pass
    _write(_work(storage) / "ok.txt", "x")
    assert "ok.txt" in view.entries(PurePosixPath("/work"))
    assert all(name.isprintable() for name in view.entries(PurePosixPath("/work")))


# --- links resolve in pod-path space --------------------------------------------------------


def test_an_absolute_link_into_a_shared_mount(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    (_work(storage) / "KubeCoder").mkdir(parents=True, exist_ok=True)
    os.symlink("/work/KubeCoderSpecs/plan.md", _work(storage) / "KubeCoder" / "plan-link")
    resolved = view.resolve("/work/KubeCoder/plan-link")
    assert resolved == view.resolve("/work/KubeCoderSpecs/plan.md")
    assert _read(view, "/work/KubeCoder/plan-link") == "the shared clone"


def test_an_absolute_link_out_of_a_shared_mount_names_this_envs_folder(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    # The clone is mounted into every env of the project: an absolute target is a pod path, so it
    # lands in the env being read, never in a host directory of the same spelling.
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "notes.md", "this env's notes")
    os.symlink("/work/KubeCoder/notes.md", _clone(storage, SPECS_URL) / "notes-link")
    assert _read(view, "/work/KubeCoderSpecs/notes-link") == "this env's notes"


def test_a_relative_link_across_a_mount_boundary(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "notes.md", "this env's notes")
    os.symlink("../KubeCoder/notes.md", _clone(storage, SPECS_URL) / "rel-link")
    resolved = view.resolve("/work/KubeCoderSpecs/rel-link")
    assert resolved.path == PurePosixPath("/work/KubeCoder/notes.md")


def test_a_directory_link_and_dot_dot_after_it(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_clone(storage, SPECS_URL) / "plan.md", "the shared clone")
    (_work(storage) / "KubeCoder").mkdir(parents=True, exist_ok=True)
    os.symlink("/work/KubeCoderSpecs", _work(storage) / "KubeCoder" / "specs")
    assert _read(view, "/work/KubeCoder/specs/plan.md") == "the shared clone"
    # `..` applies to where the link led, as the kernel resolves it.
    assert view.resolve("/work/KubeCoder/specs/..").path == PurePosixPath("/work")


def test_an_unfollowed_final_link_is_a_link(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _work(storage).mkdir(parents=True, exist_ok=True)
    os.symlink("/etc/passwd", _work(storage) / "escape")
    resolved = view.resolve("/work/escape", follow_final=False)
    assert resolved == view.resolve("/work/escape", follow_final=False)
    assert resolved.kind is Kind.LINK


@pytest.mark.parametrize(
    "target",
    [
        "/etc/passwd",
        "../../../../etc/passwd",
        "..",
        # The host path of the env's own state/ is a pod path the pod does not have.
        "STATE",
    ],
)
def test_a_link_leaving_work_is_refused(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    target: str,
) -> None:
    view = _view(aligned, storage, metadata_store)
    _work(storage).mkdir(parents=True, exist_ok=True)
    if target == "STATE":
        target = str(storage.env_dir(ENV_ID) / "state")
    os.symlink(target, _work(storage) / "escape")
    with pytest.raises(OutsideWork):
        view.resolve("/work/escape")
    with pytest.raises(OutsideWork):
        view.resolve("/work/escape/anything")
    assert view.link_kind(PurePosixPath("/work/escape")) is Kind.FILE


def test_a_link_loop_ends_in_an_error(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _work(storage).mkdir(parents=True, exist_ok=True)
    os.symlink("/work/b", _work(storage) / "a")
    os.symlink("a", _work(storage) / "b")
    with pytest.raises(LinkLoop):
        view.resolve("/work/a")
    os.symlink("self", _work(storage) / "self")
    with pytest.raises(LinkLoop):
        view.resolve("/work/self/x")


# --- what the path spells --------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "work/KubeCoder",
        "KubeCoder/notes.md",
        "",
        "/",
        "/etc/passwd",
        "/home/dev/.claude.json",
        "/workx/a",
        "/work/..",
        "/work/../etc",
        "/work/KubeCoder/../../var/lib/kubecoder-worker",
    ],
)
def test_a_path_outside_work_is_refused(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore, path: str
) -> None:
    view = _view(aligned, storage, metadata_store)
    with pytest.raises(OutsideWork):
        view.resolve(path)


def test_slashes_and_dots_normalise(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "notes.md", "x")
    assert view.resolve("//work//KubeCoder/./notes.md").path == PurePosixPath(
        "/work/KubeCoder/notes.md"
    )
    assert view.resolve("/work/KubeCoder/").path == PurePosixPath("/work/KubeCoder")
    assert view.resolve("/work/../work/KubeCoder").path == PurePosixPath("/work/KubeCoder")


def test_missing_components(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "notes.md", "x")
    assert view.resolve("/work/KubeCoder/nope").kind is Kind.MISSING
    assert view.resolve("/work/nope/deeper").kind is Kind.MISSING
    # A component beneath a file names nothing.
    assert view.resolve("/work/KubeCoder/notes.md/x").kind is Kind.MISSING
    # `..` cannot climb back out of a component that does not exist.
    with pytest.raises(PathNotFound):
        view.resolve("/work/nope/../KubeCoder")
    with pytest.raises(PathNotFound):
        view.resolve("/work/KubeCoder/\x00")
    with pytest.raises(PathNotFound):
        view.open(PurePosixPath("/work/KubeCoder/nope"), os.O_RDONLY)


# --- the guarantee holds at use ---------------------------------------------------------------


def test_a_directory_swapped_for_a_link_after_the_check_fails_the_open(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    tmp_path: Path,
) -> None:
    view = _view(aligned, storage, metadata_store)
    _write(_work(storage) / "KubeCoder" / "sub" / "f.txt", "inside")
    outside = _write(tmp_path / "outside" / "f.txt", "OUTSIDE").parent
    resolved = view.resolve("/work/KubeCoder/sub/f.txt")
    # A running pod swaps the directory for a link to somewhere the share's root owner can read.
    (_work(storage) / "KubeCoder" / "sub").rename(_work(storage) / "KubeCoder" / "old")
    os.symlink(outside, _work(storage) / "KubeCoder" / "sub")
    with pytest.raises(PathChanged):
        view.open(resolved.path, os.O_RDONLY)


@pytest.mark.parametrize("flags", [os.O_RDONLY, os.O_PATH])
def test_a_file_swapped_for_a_link_after_the_check_fails_the_open(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    tmp_path: Path,
    flags: int,
) -> None:
    view = _view(aligned, storage, metadata_store)
    target = _write(_work(storage) / "KubeCoder" / "f.txt", "inside")
    outside = _write(tmp_path / "outside.txt", "OUTSIDE")
    resolved = view.resolve("/work/KubeCoder/f.txt")
    target.unlink()
    os.symlink(outside, target)
    with pytest.raises(PathChanged):
        view.open(resolved.path, flags)


# --- what a write creates ---------------------------------------------------------------------


def test_absent_dirs_are_the_deepest_mounts_missing_components_outermost_first(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    (_work(storage) / "KubeCoder" / "docs").mkdir()
    assert view.absent_dirs(PurePosixPath("/work/KubeCoder/docs")) == []
    assert view.absent_dirs(PurePosixPath("/work/KubeCoder/docs/a/b")) == [
        PurePosixPath("/work/KubeCoder/docs/a"),
        PurePosixPath("/work/KubeCoder/docs/a/b"),
    ]
    # The inner shared clone is not on the share: its mount's own root is among them, and the
    # outer mount's directories above it are not.
    _clone(storage, SPECS_URL)
    assert view.absent_dirs(PurePosixPath("/work/KubeCoderSpecs/inner/x")) == [
        PurePosixPath("/work/KubeCoderSpecs/inner"),
        PurePosixPath("/work/KubeCoderSpecs/inner/x"),
    ]


def test_absent_dirs_refuse_a_component_that_is_not_a_directory(
    aligned: ControllerConfig, storage: StorageManager, metadata_store: MetadataStore
) -> None:
    view = _view(aligned, storage, metadata_store)
    (_work(storage) / "KubeCoder" / "notes.md").write_text("x", encoding="utf-8")
    os.symlink("notes.md", _work(storage) / "KubeCoder" / "link")
    with pytest.raises(NotADirectory, match="/work/KubeCoder/notes.md"):
        view.absent_dirs(PurePosixPath("/work/KubeCoder/notes.md/a"))
    with pytest.raises(PathChanged):
        view.absent_dirs(PurePosixPath("/work/KubeCoder/link/a"))


def test_make_dirs_creates_what_is_missing_with_its_mode_and_owner(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = _view(aligned, storage, metadata_store)
    owners: dict[int, tuple[int, int]] = {}
    monkeypatch.setattr(
        os, "fchown", lambda fd, uid, gid: owners.update({os.fstat(fd).st_ino: (uid, gid)})
    )
    fd = view.make_dirs(PurePosixPath("/work/KubeCoder/a/b"), mode=0o750, owner=4242)
    try:
        created = [_work(storage) / "KubeCoder" / "a", _work(storage) / "KubeCoder" / "a" / "b"]
        assert os.fstat(fd).st_ino == created[-1].stat().st_ino
    finally:
        os.close(fd)
    assert [stat.S_IMODE(p.stat().st_mode) for p in created] == [0o750, 0o750]
    assert owners == {p.stat().st_ino: (4242, 4242) for p in created}


def test_make_dirs_never_creates_a_mount_root_and_never_follows_a_link(
    aligned: ControllerConfig,
    storage: StorageManager,
    metadata_store: MetadataStore,
    tmp_path: Path,
) -> None:
    view = _view(aligned, storage, metadata_store)
    with pytest.raises(PathNotFound):
        view.make_dirs(PurePosixPath("/work/KubeCoderSpecs/a"), mode=0o755, owner=os.getuid())
    assert not storage.shared_repo_dir(ENV_ID, repo_slug(SPECS_URL, "github.com")).exists()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, _work(storage) / "KubeCoder" / "escape")
    with pytest.raises(PathChanged):
        view.make_dirs(PurePosixPath("/work/KubeCoder/escape/a"), mode=0o755, owner=os.getuid())
    assert list(outside.iterdir()) == []
