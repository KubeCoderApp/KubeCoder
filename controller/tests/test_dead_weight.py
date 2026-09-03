"""TS-08 — DeadWeightDetector: shadowed (per-env) + orphaned (project-wide) + the M1 fail-safe
shared-union (slice 058, D122, CT-10/CT-11/Q2/Q5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from kubecoder_contracts import DeadWeightKind, EnvMode
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.dead_weight import DeadWeightDetector
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.storage import StorageManager

from .conftest import SAMPLE_CONFIG, write_env

# repo_slug(_URL) -> netide-thing; parse_github_repo(_URL) -> netide/Thing
_URL = "https://github.com/netide/Thing.git"
_SHARED = {"url": _URL, "path": "libs/thing", "shared": True}


def _setup(tmp_path: Path) -> tuple[DeadWeightDetector, MetadataStore, StorageManager]:
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "storage": {**SAMPLE_CONFIG["storage"], "zfsMountPath": str(tmp_path)}}
    )
    meta = MetadataStore(tmp_path)
    storage = StorageManager(config)
    return DeadWeightDetector(meta, storage, config.github.clone_host), meta, storage


def _detect(detector, meta_store, env_id, env_ids):
    meta = meta_store.read(env_id)
    index = detector.build_index(env_ids)
    return detector.detect(env_id, meta, index)


def test_shadowed_reported_for_now_shared_repo(tmp_path: Path) -> None:
    # TS-08-01 (CT-10): a leftover work/<path>/.git for a now-shared repo → shadowed copy.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)

    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"])

    assert len(copies) == 1
    c = copies[0]
    assert c.kind == DeadWeightKind.shadowed
    assert c.repo == "netide/Thing"  # parsed owner/Name
    assert c.location == "libs/thing"


def test_shadowed_absent_when_no_checkout(tmp_path: Path) -> None:
    # A now-shared repo with NO leftover work/ checkout is not shadowed.
    detector, meta, _storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"])
    assert copies == []


def test_a_recovery_env_reports_neither_kind(tmp_path: Path) -> None:
    # BOTH passes read the declared mode (slice 151, R7). A recovery env's config.yaml was refused,
    # so its pod is the floor — no `repos`, hence no /work/libs/thing overmount — and the checkout
    # the refused file would name is the live tree the agent sees there: the shadowed pass skips it
    # (and EP-01, re-detecting through here, stops deleting it). The same file is void as evidence
    # for the project's shared-repo union, so the orphaned pass's fail-safe suppresses it too: the
    # env cannot say which clones it still shares, and a clone is never deleted on a guess.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)
    (storage.shared_repo_dir("proj-a1b2c3", "netide-other") / ".git").mkdir(parents=True)
    meta.set_mode("proj-a1b2c3", EnvMode.recovery, "tools[0].name: 'dev' is reserved")

    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"])

    assert copies == []
    assert detector.build_index(["proj-a1b2c3"])["proj"].complete is False


def test_a_stopped_recovery_env_is_still_skipped(tmp_path: Path) -> None:
    # THE WINDOW THIS CLOSES. The marker this replaced described the pod composed under the current
    # op, so a stop erased it and the very same checkout became deletable while the env sat idle —
    # the state most environments spend most of their life in. The mode is durable, so the skip is
    # too: the op is `stop` here and nothing is offered.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)
    meta.set_mode("proj-a1b2c3", EnvMode.recovery, "tools[0].name: 'dev' is reserved")
    meta.set_op("proj-a1b2c3", EnvOp.stop)

    assert _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"]) == []


def test_shadowed_not_reported_for_an_unparseable_manifest(tmp_path: Path) -> None:
    # slice 142 (V15): since the shadowed pass reads the file itself, an UNMARKED env whose own
    # on-disk config.yaml no longer parses reports nothing — `load_manifest_or_none` degrades it to
    # None and there is no manifest to name a shared repo, so the leftover checkout stays unreported
    # (the fail-safe under-report direction, distinct from the marked env's gate above).
    # `_detect` is called unwrapped on purpose: `detect`'s Q5 fault isolation returns `[]` for a
    # raise too, so only the bare call tells "nothing to report" from "it blew up".
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)
    manifest_path = storage.work_dir("proj-a1b2c3") / "Repo" / ".kubecoder" / "config.yaml"
    manifest_path.write_text("repos: [oops\n", encoding="utf-8")

    index = detector.build_index(["proj-a1b2c3"])
    assert detector._detect("proj-a1b2c3", meta.read("proj-a1b2c3"), index) == []


@pytest.mark.parametrize("primary_path", ["Repo", "Repo/"])
def test_primary_checkout_never_shadowed(tmp_path: Path, primary_path: str) -> None:
    # slice 130: an on-disk manifest whose extra path IS the primary repo's checkout dir ('Repo',
    # from 'ns/Repo') must NOT report that checkout as shadowed — reporting it offers the env's own
    # `.kubecoder/config.yaml` to the bot's Delete / EP-01. The detector reads the raw on-disk
    # manifest itself, so an in-pod edit reaches it past no admission guard at all.
    # Either spelling names that one directory, and the guard compares as a path. One per case: the
    # contract's own dedup (slice 149) refuses the two spellings inside a single manifest.
    detector, meta, storage = _setup(tmp_path)
    collide = {"url": "https://github.com/pvginkel/Alpha.git", "path": primary_path, "shared": True}
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [collide, _SHARED]})
    (storage.work_dir("proj-a1b2c3") / "Repo" / ".git").mkdir(parents=True)
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)

    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"])

    # only the genuine leftover — the primary checkout is not in the report at all
    assert [c.location for c in copies] == ["libs/thing"]


def test_orphaned_reported_when_no_env_shares_it(tmp_path: Path) -> None:
    # TS-08-02 (CT-11): a repos/<repo-slug> clone that no project env marks shared → orphaned copy.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})  # shares nothing
    (storage.shared_repo_dir("proj-a1b2c3", "netide-thing") / ".git").mkdir(parents=True)

    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3"])

    assert len(copies) == 1
    assert copies[0].kind == DeadWeightKind.orphaned
    assert copies[0].repo == "netide-thing"
    assert copies[0].location == "netide-thing"


def test_orphaned_not_reported_when_a_sibling_still_shares_it(tmp_path: Path) -> None:
    # TS-08-03 (Q2): a clone a SIBLING env still marks shared is NOT orphaned (project-wide union).
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})  # this env shares nothing
    write_env(meta, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED]})  # sibling shares R
    (storage.shared_repo_dir("proj-a1b2c3", "netide-thing") / ".git").mkdir(parents=True)

    copies = _detect(detector, meta, "proj-a1b2c3", ["proj-a1b2c3", "proj-b4c5d6"])

    assert copies == []  # a sibling still shares it → never orphaned


def test_m1_incomplete_union_suppresses_orphaned(tmp_path: Path) -> None:
    # TS-08-06 (M1): A and B both share R; B's manifest is transiently unreadable (mid-reset:
    # work/ wiped) → the union for the project is complete=False → R is NOT reported orphaned for A
    # (fail safe). Contrast: with B readable and R dropped, R IS reported orphaned.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})  # A shares nothing right now
    write_env(meta, "proj-b4c5d6", "ns/Repo", manifest={"repos": [_SHARED]})  # B still shares R
    (storage.shared_repo_dir("proj-a1b2c3", "netide-thing") / ".git").mkdir(parents=True)

    # Simulate B mid-reset: its work/ (incl. .kubecoder/config.yaml) is wiped → manifest unreadable.
    import shutil

    shutil.rmtree(storage.work_dir("proj-b4c5d6"))

    index = detector.build_index(["proj-a1b2c3", "proj-b4c5d6"])
    assert index["proj"].complete is False  # an unreadable sibling widens uncertainty
    a_meta = meta.read("proj-a1b2c3")
    assert detector.detect("proj-a1b2c3", a_meta, index) == []  # orphaned suppressed

    # Contrast: B readable but R dropped from B's manifest → the clone IS orphaned.
    write_env(meta, "proj-b4c5d6", "ns/Repo", manifest={"repos": []})
    index2 = detector.build_index(["proj-a1b2c3", "proj-b4c5d6"])
    assert index2["proj"].complete is True
    copies = detector.detect("proj-a1b2c3", a_meta, index2)
    assert [c.kind for c in copies] == [DeadWeightKind.orphaned]


def test_build_index_unions_shared_and_stays_complete_when_all_readable(tmp_path: Path) -> None:
    detector, meta, _storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    write_env(meta, "proj-b4c5d6", "ns/Repo", manifest={"repos": []})
    index = detector.build_index(["proj-a1b2c3", "proj-b4c5d6"])
    assert index["proj"].complete is True
    assert index["proj"].shared == {"netide-thing": _URL}


def test_detect_fault_isolated_to_empty_on_failure(tmp_path: Path) -> None:
    # Q5: a detection failure (here a stat that blows up) degrades THIS env's own list to []
    # rather than raising, so one env can never crash the whole snapshot/list.
    detector, meta, storage = _setup(tmp_path)
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)
    a_meta = meta.read("proj-a1b2c3")
    index = detector.build_index(["proj-a1b2c3"])  # built before the fault is injected

    def boom(_env_id: str) -> Path:
        raise RuntimeError("stat blew up")

    detector._storage.work_dir = boom  # type: ignore[method-assign]
    assert detector.detect("proj-a1b2c3", a_meta, index) == []


def test_detector_derives_against_the_configured_clone_host(tmp_path: Path) -> None:
    # slice 202: the detector reads shared urls straight off disk, so it derives their slug and
    # owner/Name against the deployment's github.cloneHost — a retargeted deployment's own shared
    # repo is a known one, not an unparseable url that widens the union to incomplete.
    config = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "storage": {**SAMPLE_CONFIG["storage"], "zfsMountPath": str(tmp_path)},
            "github": {"cloneHost": "ghe.example"},
        }
    )
    meta = MetadataStore(tmp_path)
    storage = StorageManager(config)
    detector = DeadWeightDetector(meta, storage, config.github.clone_host)
    shared = {"url": "https://ghe.example/netide/Thing.git", "path": "libs/thing", "shared": True}
    write_env(meta, "proj-a1b2c3", "ns/Repo", manifest={"repos": [shared]})
    (storage.work_dir("proj-a1b2c3") / "libs" / "thing" / ".git").mkdir(parents=True)

    index = detector.build_index(["proj-a1b2c3"])
    copies = detector.detect("proj-a1b2c3", meta.read("proj-a1b2c3"), index)

    (share,) = index.values()
    assert share.complete is True
    assert share.shared == {"netide-thing": shared["url"]}
    assert [(c.kind, c.repo) for c in copies] == [(DeadWeightKind.shadowed, "netide/Thing")]
