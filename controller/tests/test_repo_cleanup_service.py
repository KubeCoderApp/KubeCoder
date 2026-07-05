"""TS-09 — RepoCleanupService (EP-01): delete exactly one reported dead-weight copy, refuse a
non-dead-weight / stale / incomplete-union target, never auto-delete (slice 058, D122,
CT-12/CT-13/Q2/Q4)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kubecoder_contracts import DeadWeightKind, RepoCleanupRequest
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.metadata import MetadataStore

from .conftest import make_context, write_env

_URL = "https://github.com/netide/Thing.git"  # repo_slug -> netide-thing
_SHARED = {"url": _URL, "path": "libs/thing", "shared": True}


def _svc(config, settings, metadata_store):
    return make_context(config, settings, metadata_store).repo_cleanup_service


def _project_root(metadata_store: MetadataStore, env_id: str) -> Path:
    return metadata_store.env_dir(env_id).parent.parent  # <root>/<slug>


def _seed_shadowed(metadata_store: MetadataStore, env_id: str = "proj-a1b2c3") -> Path:
    write_env(metadata_store, env_id, "ns/Repo", manifest={"repos": [_SHARED]})
    copy = metadata_store.env_dir(env_id) / "work" / "libs" / "thing"
    (copy / ".git").mkdir(parents=True)
    return copy


def _seed_orphaned(metadata_store: MetadataStore, env_id: str = "proj-a1b2c3") -> Path:
    write_env(metadata_store, env_id, "ns/Repo", manifest={"repos": []})
    clone = _project_root(metadata_store, env_id) / "repos" / "netide-thing"
    (clone / ".git").mkdir(parents=True)
    return clone


def test_cleanup_deletes_shadowed_and_clears_report(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-01 (CT-12): a reported shadowed copy is deleted; the returned snapshot no longer reports
    # it.
    svc = _svc(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)

    env = svc.cleanup(
        "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.shadowed, location="libs/thing")
    )

    assert not copy.exists()
    assert env.dead_weight_copies == []


def test_cleanup_deletes_orphaned_and_clears_report(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-02 (CT-12): a reported orphaned clone is deleted; the returned snapshot drops it.
    svc = _svc(config, settings, metadata_store)
    clone = _seed_orphaned(metadata_store)

    env = svc.cleanup(
        "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.orphaned, location="netide-thing")
    )

    assert not clone.exists()
    assert env.dead_weight_copies == []


def test_cleanup_refuses_still_shared_clone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-03 (CT-12/Q2): a clone a SIBLING env still marks shared is not a reported orphaned copy
    # → 409, nothing deleted.
    svc = _svc(config, settings, metadata_store)
    clone = _seed_orphaned(metadata_store, "proj-a1b2c3")
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED]})  # sibling

    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "proj-a1b2c3",
            RepoCleanupRequest(kind=DeadWeightKind.orphaned, location="netide-thing"),
        )

    assert exc.value.problem.status == 409
    assert clone.exists()  # nothing deleted


def test_cleanup_stale_location_is_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-04 (Q4): a well-formed location that matches no currently-reported copy → 409.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})

    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.orphaned, location="ghost-slug")
        )
    assert exc.value.problem.status == 409


def test_cleanup_unknown_env_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-05: an unknown env → 404.
    svc = _svc(config, settings, metadata_store)
    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "ghost-abc123", RepoCleanupRequest(kind=DeadWeightKind.shadowed, location="x")
        )
    assert exc.value.problem.status == 404


@pytest.mark.parametrize("bad", ["/abs/path", "../escape", "a/../b", ""])
def test_cleanup_malformed_location_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, bad: str
) -> None:
    # TS-09-05 (Q4): an absolute / traversing / empty location → 422 (structural).
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.shadowed, location=bad)
        )
    assert exc.value.problem.status == 422


def test_cleanup_incomplete_union_refuses_orphaned(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-07 (M1): a sibling env's manifest transiently unreadable → the project union is
    # incomplete → an orphaned delete during the window is 409, the still-shared clone is NOT
    # deleted.
    svc = _svc(config, settings, metadata_store)
    clone = _seed_orphaned(metadata_store, "proj-a1b2c3")
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED]})  # shares R
    shutil.rmtree(metadata_store.env_dir("proj-b4c5d6") / "work")  # B mid-reset → manifest gone

    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "proj-a1b2c3",
            RepoCleanupRequest(kind=DeadWeightKind.orphaned, location="netide-thing"),
        )

    assert exc.value.problem.status == 409
    assert clone.exists()  # the still-shared clone is never deleted during the incomplete window


def test_cleanup_shadowed_accepts_interior_slash(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-08 (m4): a multi-segment location 'libs/thing' (ExtraRepo.path) is accepted and deletes
    # exactly work/libs/thing.
    svc = _svc(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)
    assert copy.exists()

    svc.cleanup(
        "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.shadowed, location="libs/thing")
    )

    assert not copy.exists()
    assert copy.parent.is_dir()  # only the leaf removed


def test_cleanup_symlinked_escape_is_409_not_500(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Minor 1: a reported orphaned copy that is actually a symlink escaping the project tree (its
    # target holds .git, so the detector follows the link and reports it orphaned). EP-01 matches
    # the reported copy, but the bounded delete's resolve()+is_relative_to guard refuses it → this
    # must surface as a clean 409 (a state conflict), NOT a 500, and the target is NOT deleted.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    # A dir OUTSIDE the zfs root, holding a .git, plus a repos/<name> symlink pointing at it.
    outside = metadata_store.root.parent / "outside-tree"
    (outside / ".git").mkdir(parents=True)
    repos = _project_root(metadata_store, "proj-a1b2c3") / "repos"
    repos.mkdir(parents=True)
    (repos / "escaper").symlink_to(outside)

    with pytest.raises(ProblemException) as exc:
        svc.cleanup(
            "proj-a1b2c3", RepoCleanupRequest(kind=DeadWeightKind.orphaned, location="escaper")
        )

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"
    assert (outside / ".git").exists()  # the escaping symlink's target was NOT deleted
    assert (repos / "escaper").is_symlink()  # the symlink itself is left in place
