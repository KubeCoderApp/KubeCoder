"""TS-09 — RepoCleanupService (EP-01): re-detect the env's dead weight and remove ALL of it, never
touch what is not currently reported, never auto-delete (slice 058/103, D122, CT-12/CT-13/CT-14/
Q2/Q4)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kubecoder_contracts import DeadWeightCopy, DeadWeightKind, EnvMode
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.metadata import MetadataStore

from .conftest import RecordingFleetHub, make_context, write_env

_URL = "https://github.com/netide/Thing.git"  # repo_slug -> netide-thing
_SHARED = {"url": _URL, "path": "libs/thing", "shared": True}
_URL2 = "https://github.com/netide/Other.git"  # repo_slug -> netide-other
_SHARED2 = {"url": _URL2, "path": "libs/other", "shared": True}


def _svc(config, settings, metadata_store):
    return make_context(config, settings, metadata_store).repo_cleanup_service


def _svc_and_hub(config, settings, metadata_store):
    """The wired service plus the pushed-state hub its reconcile feeds (slice 173).

    ``hub._last`` also takes a cold-path seed from ``EnvStateHub._attach``
    (env_state_stream.py) when a subscriber attaches before anything has reconciled the env, so
    an entry there is proof a reconcile ran only while nothing has opened a stream — which is
    exactly the case below: these tests attach no subscriber, so ``publish`` is the only writer
    and the entry carries exactly the projection it published."""
    ctx = make_context(config, settings, metadata_store)
    return ctx.repo_cleanup_service, ctx.env_state_hub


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


def test_cleanup_deletes_every_reported_copy_of_both_kinds(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-01 (CT-12/CT-14): the bulk action removes ALL currently-reported dead weight in one
    # call — several shadowed copies AND several orphaned clones — and the returned snapshot
    # reports none left (so `cleanup_pending` drops with them).
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED, _SHARED2]})
    work = metadata_store.env_dir("proj-a1b2c3") / "work"
    shadowed = [work / "libs" / "thing", work / "libs" / "other"]
    repos_root = _project_root(metadata_store, "proj-a1b2c3") / "repos"
    orphaned = [repos_root / "stale-one", repos_root / "stale-two"]
    for path in shadowed + orphaned:
        (path / ".git").mkdir(parents=True)

    env = svc.cleanup("proj-a1b2c3")

    assert [p for p in shadowed + orphaned if p.exists()] == []
    assert env.issues == []  # nothing left to report on the channel
    assert env.cleanup_pending is False
    # The reply names every copy it removed, each by kind and the locator it was removed at.
    assert sorted((c.kind.value, c.location) for c in env.removed_copies) == [
        ("orphaned", "stale-one"),
        ("orphaned", "stale-two"),
        ("shadowed", "libs/other"),
        ("shadowed", "libs/thing"),
    ]


def test_cleanup_with_no_dead_weight_is_a_success(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-14: nothing detected means nothing removed and the call SUCCEEDS with the unchanged env —
    # the retired per-copy 409 has no bulk equivalent, because there is no target to reject.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})

    env = svc.cleanup("proj-a1b2c3")

    assert env.env_id == "proj-a1b2c3"
    assert env.issues == []
    assert env.cleanup_pending is False
    assert env.removed_copies == []


def test_cleanup_is_idempotent(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-14: an operator who taps Clean up twice gets a success and an env with no dead weight —
    # the second call detects nothing and is not an error.
    svc = _svc(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)

    svc.cleanup("proj-a1b2c3")
    env = svc.cleanup("proj-a1b2c3")

    assert not copy.exists()
    assert env.issues == []
    assert env.cleanup_pending is False


def test_cleanup_leaves_a_still_shared_clone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-03 (CT-12/Q2): a clone a SIBLING env still marks shared is not detected as orphaned, so
    # the bulk removal never reaches it — the call succeeds and the clone survives.
    svc = _svc(config, settings, metadata_store)
    clone = _seed_orphaned(metadata_store, "proj-a1b2c3")
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED]})  # sibling

    env = svc.cleanup("proj-a1b2c3")

    assert clone.exists()  # nothing deleted
    assert env.issues == []  # …and it was never reported as dead weight


def test_cleanup_incomplete_union_leaves_orphaned_but_still_clears_shadowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-07 (M1): a sibling env's manifest transiently unreadable → the project union is
    # incomplete → NO orphaned copy is detected, so the bulk removal cannot delete the still-shared
    # clone. The fail-safe is scoped to orphaned detection: this env's shadowed copy still goes.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    shadowed = metadata_store.env_dir("proj-a1b2c3") / "work" / "libs" / "thing"
    (shadowed / ".git").mkdir(parents=True)
    clone = _project_root(metadata_store, "proj-a1b2c3") / "repos" / "netide-other"
    (clone / ".git").mkdir(parents=True)
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED2]})  # shares it
    shutil.rmtree(metadata_store.env_dir("proj-b4c5d6") / "work")  # B mid-reset → manifest gone

    svc.cleanup("proj-a1b2c3")

    assert clone.exists()  # the still-shared clone is never deleted during the incomplete window
    assert not shadowed.exists()


def test_cleanup_never_reaches_a_live_work_tree(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-12/CT-13, and the bound on the bulk form's blast radius: one tap now executes the
    # detector's WHOLE output, so the detector is the only thing standing between this action and
    # live work. A checkout for an extra repo the env does NOT mark shared is live work, not a
    # shadowed leftover, and must be neither reported nor removed — nor may the env's own primary
    # checkout be, which is not a manifest extra at all.
    svc = _svc(config, settings, metadata_store)
    write_env(
        metadata_store,
        "proj-a1b2c3",
        "ns/Repo",
        manifest={"repos": [{"url": _URL, "path": "libs/thing", "shared": False}]},
    )
    work = metadata_store.env_dir("proj-a1b2c3") / "work"
    live = work / "libs" / "thing"
    (live / ".git").mkdir(parents=True)

    env = svc.cleanup("proj-a1b2c3")

    assert (live / ".git").is_dir()  # the live extra-repo checkout survives the bulk cleanup
    assert (work / "Repo").is_dir()  # so does the primary checkout
    assert env.issues == []  # and neither was ever reported as dead weight


def test_cleanup_never_reaches_a_recovery_envs_work_tree(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same bound, for an env in RECOVERY mode (slice 151, R7). Its `.kubecoder/config.yaml` was
    # refused, so its pod is the floor — no `repos`, so no overmount hides that checkout and it is
    # the tree the agent is working in. EP-01 re-detects through the same detector, so the tree it
    # used to delete with nothing ever reporting it now survives.
    svc = _svc(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)
    metadata_store.set_mode("proj-a1b2c3", EnvMode.recovery, "tools[0].name: 'dev' is reserved")

    env = svc.cleanup("proj-a1b2c3")

    assert (copy / ".git").is_dir()
    assert env.cleanup_pending is False


def test_cleanup_unknown_env_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-05: an unknown env → 404.
    svc = _svc(config, settings, metadata_store)
    with pytest.raises(ProblemException) as exc:
        svc.cleanup("ghost-abc123")
    assert exc.value.problem.status == 404


def test_cleanup_shadowed_accepts_interior_slash(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-08 (m4): a multi-segment location 'libs/thing' (ExtraRepo.path) is accepted and deletes
    # exactly work/libs/thing.
    svc = _svc(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)
    assert copy.exists()

    svc.cleanup("proj-a1b2c3")

    assert not copy.exists()
    assert copy.parent.is_dir()  # only the leaf removed


def test_cleanup_refuses_a_traversing_detected_location(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # m4: `_is_addressable` refuses a '..'-traversing detected location — it is never pointed at the
    # removal primitives, surfacing as a 409 with the target left on disk. After slice 065 R1 an
    # on-disk manifest carrying such an `ExtraRepo.path` no longer parses, so the detector can no
    # longer surface one FROM a manifest; the traversing copy is injected here instead. The guard
    # still stands (task 02 keeps it), so its behaviour when a traversing location reaches it is
    # pinned directly.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    work = metadata_store.env_dir("proj-a1b2c3") / "work"
    (work / "b" / ".git").mkdir(parents=True)
    traversing = DeadWeightCopy(kind=DeadWeightKind.shadowed, repo="ns/Repo", location="a/../b")
    monkeypatch.setattr(svc._detector, "detect", lambda *a, **k: [traversing])

    with pytest.raises(ProblemException) as exc:
        svc.cleanup("proj-a1b2c3")

    assert exc.value.problem.status == 409
    assert (work / "b").exists()  # the traversing target was NOT deleted


def test_cleanup_symlinked_escape_is_409_not_500(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Minor 1: a reported orphaned copy that is actually a symlink escaping the project tree (its
    # target holds .git, so the detector follows the link and reports it orphaned). The bulk delete
    # reaches it, but the bounded delete's resolve()+is_relative_to guard refuses it → this must
    # surface as a clean 409 (a state conflict), NOT a 500, and the target is NOT deleted.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    # A dir OUTSIDE the zfs root, holding a .git, plus a repos/<name> symlink pointing at it.
    outside = metadata_store.root.parent / "outside-tree"
    (outside / ".git").mkdir(parents=True)
    repos = _project_root(metadata_store, "proj-a1b2c3") / "repos"
    repos.mkdir(parents=True)
    (repos / "escaper").symlink_to(outside)

    with pytest.raises(ProblemException) as exc:
        svc.cleanup("proj-a1b2c3")

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"
    assert (outside / ".git").exists()  # the escaping symlink's target was NOT deleted
    assert (repos / "escaper").is_symlink()  # the symlink itself is left in place
    # ALL-REFUSED: the operator copy must not claim a partial success that did not happen — there
    # were no other copies and nothing was removed.
    assert exc.value.problem.detail is not None
    assert exc.value.problem.detail.startswith("0 of 1 leftover repository copies removed;")
    extensions = exc.value.problem.model_extra or {}
    assert extensions["removedCopies"] == []
    assert [(c["kind"], c["location"]) for c in extensions["leftInPlaceCopies"]] == [
        ("orphaned", "escaper")
    ]


def test_cleanup_escape_refuses_only_that_copy_and_says_so(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The mid-loop decision, pinned: the removals are NOT transactional and the guard is per copy,
    # so an escaping copy neither stops nor undoes the others — the genuine copies are gone and the
    # 409's detail says the others were removed rather than implying nothing happened.
    svc = _svc(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    outside = metadata_store.root.parent / "outside-tree"
    (outside / ".git").mkdir(parents=True)
    repos = _project_root(metadata_store, "proj-a1b2c3") / "repos"
    genuine = repos / "stale-one"
    (genuine / ".git").mkdir(parents=True)
    (repos / "escaper").symlink_to(outside)

    with pytest.raises(ProblemException) as exc:
        svc.cleanup("proj-a1b2c3")

    assert exc.value.problem.status == 409
    assert not genuine.exists()  # the removable copy WAS removed
    assert (outside / ".git").exists()  # the escaping one was not
    assert exc.value.problem.detail is not None
    assert exc.value.problem.detail.startswith("1 of 2 leftover repository copies removed;")
    # Beside the counts, the problem names each copy on both sides of the per-copy refusal.
    extensions = exc.value.problem.model_extra or {}
    assert [(c["kind"], c["location"]) for c in extensions["removedCopies"]] == [
        ("orphaned", "stale-one")
    ]
    assert [(c["kind"], c["location"]) for c in extensions["leftInPlaceCopies"]] == [
        ("orphaned", "escaper")
    ]


# --- the pushed-state reconcile (slice 173) ---------------------------------------------


def test_cleanup_publishes_the_cleared_env_to_the_pushed_state(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The action reaches no watch and no worker status, so nothing else would ever poke a
    # reconcile: without this the VS Code window an operator is looking at keeps rendering the
    # dead-weight warning off a pushed record that is already wrong.
    svc, hub = _svc_and_hub(config, settings, metadata_store)
    copy = _seed_shadowed(metadata_store)
    assert copy.exists()
    assert hub._last == {}  # nothing has reconciled this env yet

    svc.cleanup("proj-a1b2c3")

    published = hub._last["proj-a1b2c3"]
    assert published.cleanup_pending is False
    assert published.issues == []


def test_cleanup_publishes_the_arm_that_answers_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The refusal is raised AFTER the removable copies are gone and is explicitly not rolled back,
    # so the projection has moved even though the caller gets an error — that arm needs the frame
    # as much as the success arm does.
    svc, hub = _svc_and_hub(config, settings, metadata_store)
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    outside = metadata_store.root.parent / "outside-tree"
    (outside / ".git").mkdir(parents=True)
    repos = _project_root(metadata_store, "proj-a1b2c3") / "repos"
    (repos / "stale-one" / ".git").mkdir(parents=True)
    (repos / "escaper").symlink_to(outside)

    with pytest.raises(ProblemException):
        svc.cleanup("proj-a1b2c3")

    # The frame carries the truth after the partial removal: the refused copy is still dead
    # weight, so the warning stands rather than being cleared by an action that half-worked.
    assert hub._last["proj-a1b2c3"].cleanup_pending is True


def test_cleanup_of_an_unknown_env_publishes_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The 404 arm returns before anything is detected or deleted — there is nothing to publish.
    svc, hub = _svc_and_hub(config, settings, metadata_store)

    with pytest.raises(ProblemException):
        svc.cleanup("ghost-abc123")

    assert hub._last == {}


def test_cleanup_publishes_one_state_frame_clearing_the_pending_flag(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The fleet-stream half of the same reconcile: ``issues`` and ``cleanup_pending`` move on the
    # projection, so the cleanup also re-renders the env's standing detail card at the bot — which
    # is what clears the dead-weight warning THERE (V16). One frame, not two.
    fleet = RecordingFleetHub(metadata_store.root)
    ctx = make_context(config, settings, metadata_store, fleet_hub=fleet)
    _seed_shadowed(metadata_store)
    ctx.watch._on_change("proj-a1b2c3")  # first sight: the pending warning is the baseline
    fleet.published.clear()

    ctx.repo_cleanup_service.cleanup("proj-a1b2c3")

    assert [e.env_id for e in fleet.published] == ["proj-a1b2c3"]
    assert fleet.published[0].cleanup_pending is False
