from __future__ import annotations

import os
from pathlib import Path

import pytest

import kubecoder_controller.storage as storage_mod
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.storage import StorageManager

from .conftest import SAMPLE_CONFIG

HOME_UID = 1000  # config.storage.home_uid's default — the uid the env pod (and the worker) runs as
# A uid the non-root test runner is NOT, so a real os.chown to it fails EPERM. Chowning to
# HOME_UID (the runner's own uid) no-ops, which vacuously skips the chown-tolerance branch — the
# defect #207 fixed; pinning this uid makes the log-not-raise path genuinely run.
FOREIGN_UID = 65534


def _manager(tmp_path: Path) -> StorageManager:
    data = {**SAMPLE_CONFIG, "storage": {**SAMPLE_CONFIG["storage"], "zfsMountPath": str(tmp_path)}}
    return StorageManager(ControllerConfig.model_validate(data))


def _foreign_uid_manager(tmp_path: Path) -> StorageManager:
    """A manager whose home uid is a FOREIGN uid (:data:`FOREIGN_UID`), so a real ``os.chown`` to
    it fails EPERM on a non-root runner and the chown-tolerance branch actually runs — instead of
    the no-op a chown-to-self (``HOME_UID`` == the runner's own uid) would be (#207)."""
    data = {
        **SAMPLE_CONFIG,
        "storage": {
            **SAMPLE_CONFIG["storage"],
            "zfsMountPath": str(tmp_path),
            "homeUid": FOREIGN_UID,
        },
    }
    return StorageManager(ControllerConfig.model_validate(data))


def _chown_spy(monkeypatch) -> list[tuple[Path, int, int, bool]]:
    """Record every ``os.chown`` the storage module performs as ``(path, uid, gid,
    follow_symlinks)`` — the observation seam for the reconciling state chown (slice 080), which
    calls ``os.chown`` directly (like ``chown_env_work``) rather than routing through
    ``_chown_to_home_uid``. Recording instead of chowning also keeps the tests root-free."""
    calls: list[tuple[Path, int, int, bool]] = []

    def fake_chown(path, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:
        calls.append((Path(path), uid, gid, follow_symlinks))

    monkeypatch.setattr(storage_mod.os, "chown", fake_chown)
    return calls


def _root_owned(monkeypatch, *paths: Path) -> None:
    """Make ``paths`` read as ``root:root`` without root — the sweep's ownership predicate reads
    ``os.lstat(...).st_uid``, so that is the seam (a non-root suite cannot create a root-owned dir
    the way a kubelet stub is). Every other path keeps its real stat, so ``is_symlink``/``is_dir``
    are unaffected."""
    real_lstat = os.lstat
    targets = {str(path) for path in paths}

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if str(path) not in targets:
            return st
        fields = list(st)
        fields[4] = 0  # st_uid
        fields[5] = 0  # st_gid
        return os.stat_result(fields)

    monkeypatch.setattr(storage_mod.os, "lstat", fake_lstat)


def test_ensure_env_creates_tree(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], ["postgres", "minio"])
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "work").is_dir()
    # service data now lives under the sidecars/ parent (D096), not the bare env folder
    assert (base / "sidecars" / "postgres").is_dir()
    assert (base / "sidecars" / "minio").is_dir()
    assert not (base / "postgres").exists()  # the old bare location is gone
    # No per-env claude/ dir any more — the home is shared (D061).
    assert not (base / "claude").exists()


def test_ensure_env_creates_home_and_sidecars(tmp_path: Path) -> None:
    # TS-04-01 (CT-06): ensure_env provisions work/ + home/<dir> (per-env persistent overlays) +
    # sidecars/<subfolder>; the freshly-created home/ + sidecars/ dirs are chowned (a logged
    # no-op without root, so the call never raises).
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache", ".npm", ".gradle"], ["postgres"])
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "work").is_dir()
    assert (base / "home" / ".cache").is_dir()
    assert (base / "home" / ".npm").is_dir()
    assert (base / "home" / ".gradle").is_dir()
    assert (base / "sidecars" / "postgres").is_dir()


def test_ensure_env_provisions_declared_and_toolchain_overlays(tmp_path: Path) -> None:
    # TS-STO-01 (slice 054): ensure_env provisions any declared overlay dir (manifest or
    # toolchain) under <env-id>/home/<dir>, driven by the widened overlay list.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache", ".m2", ".espressif"], [])
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "home" / ".m2").is_dir()
    assert (base / "home" / ".espressif").is_dir()
    assert (base / "home" / ".cache").is_dir()


def test_reset_env_discards_the_overlays_and_sidecars(tmp_path: Path) -> None:
    # TS-STO-02 (RE-01, #84): a reset is a clean re-provision — the persistent home overlays
    # (manifest- and toolchain-declared alike) and the sidecar data are exactly what it discards,
    # alongside work/. Nothing is recreated here; the bring-up's ensure_env does that.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".m2", ".espressif"], ["postgres"])
    base = tmp_path / "env" / "envs" / "1"
    (base / "work" / "checkout").mkdir(parents=True)
    (base / "home" / ".m2" / "blob").write_text("n", encoding="utf-8")
    (base / "home" / ".espressif" / "tc").write_text("e", encoding="utf-8")
    (base / "sidecars" / "postgres" / "data").write_text("pg", encoding="utf-8")

    mgr.reset_env("env-1")

    assert not (base / "work").exists()
    assert not (base / "home").exists()
    assert not (base / "sidecars").exists()


def test_ensure_env_idempotent_preserves_checkout(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    marker = tmp_path / "env" / "envs" / "1" / "work" / "repo" / ".git"
    marker.mkdir(parents=True)
    mgr.ensure_env("env-1", [], [])  # re-running must not wipe an existing checkout
    assert marker.is_dir()


def test_ensure_env_idempotent_preserves_overlays_and_sidecars(
    tmp_path: Path, monkeypatch
) -> None:
    # TS-04-02 (CT-07): a re-bring-up (restart) re-creates only the missing dirs and explicitly
    # does NOT re-chown an already-present home/<dir> or sidecars/<subfolder> — preserving the
    # 'chown only freshly-created' invariant a sidecar that re-owned its data dir relies on.
    mgr = _manager(tmp_path)
    chowned: list[Path] = []
    monkeypatch.setattr(mgr, "_chown_to_home_uid", lambda path: chowned.append(path))

    mgr.ensure_env("env-1", [".cache"], ["postgres"])
    base = tmp_path / "env" / "envs" / "1"
    # the freshly-created home/.cache + sidecars/postgres were chowned on first run
    assert base / "home" / ".cache" in chowned
    assert base / "sidecars" / "postgres" in chowned

    # drop sentinel content into both, then re-run
    (base / "home" / ".cache" / "blob").write_text("c", encoding="utf-8")
    (base / "sidecars" / "postgres" / "data").write_text("pg", encoding="utf-8")
    chowned.clear()
    mgr.ensure_env("env-1", [".cache"], ["postgres"])

    # nothing was re-chowned (the dirs already existed) and the content survives
    assert chowned == []
    assert (base / "home" / ".cache" / "blob").read_text(encoding="utf-8") == "c"
    assert (base / "sidecars" / "postgres" / "data").read_text(encoding="utf-8") == "pg"


def test_ensure_system_home(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_system_home()
    assert (tmp_path / "system" / "home").is_dir()
    mgr.ensure_system_home()  # idempotent


def test_ensure_system_home_reconciles_dir_ownership(tmp_path: Path, monkeypatch) -> None:
    # #302 (CT-04): ensure_system_home chowns the shared home <zfs>/system/home to the home uid on
    # every bring-up — reconciling, over an ALREADY-PRESENT dir the controller did not create. The
    # hostPath mount is DirectoryOrCreate, so a pod can create the dir root:root ahead of the
    # controller; a create-once chown would leave the env (running as the home uid) unable to write
    # it, so the first env's github-auth setup step fails and the env never reaches running.
    mgr = _manager(tmp_path)
    home = tmp_path / "system" / "home"
    home.mkdir(parents=True)  # created behind the controller's back (kubelet/pod, root:root)

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_system_home()

    assert (home, HOME_UID, HOME_UID, True) in chowned  # present dir → still (re-)chowned


def test_ensure_system_home_chown_is_top_dir_only(tmp_path: Path, monkeypatch) -> None:
    # #302 (CT-04): the chown is non-recursive — it re-owns ONLY the shared-home dir itself, never
    # the operator-seeded content it holds (claude.ai credential, ~/.claude.json, dotfiles), which
    # a recursive chown would re-own to the home uid.
    mgr = _manager(tmp_path)
    home = tmp_path / "system" / "home"
    home.mkdir(parents=True)
    seeded = home / ".claude.json"
    seeded.write_text("{}", encoding="utf-8")  # operator-seeded content

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_system_home()

    assert (home, HOME_UID, HOME_UID, True) in chowned  # the dir itself is chowned…
    assert seeded not in [path for path, *_ in chowned]  # …but its content is never touched


def test_ensure_system_home_chown_tolerates_non_root(tmp_path: Path) -> None:
    # #302 (CT-04): the REAL os.chown runs here (no spy) with a FOREIGN home uid, so a non-root
    # runner hits EPERM chowning the dir — the failure must be logged, not raised, so a bring-up
    # never dies on it.
    mgr = _foreign_uid_manager(tmp_path)
    mgr.ensure_system_home()  # no raise — the EPERM chown to FOREIGN_UID is logged, not raised
    mgr.ensure_system_home()  # idempotent: a second bring-up over the present dir, no raise


# --- slice 166: home-overlay mountpoints in the shared home -----------------------------


def test_ensure_env_precreates_shared_home_mountpoints(tmp_path: Path, monkeypatch) -> None:
    # V01 (slice 166): the mountpoint the env's pod overlays at $HOME/<dir> is created in the
    # SHARED home before the pod exists, and owned to the home uid — so the kubelet mounts over an
    # existing dir and leaves its ownership alone, instead of materialising the root:root stub
    # every env that does NOT declare the overlay then meets on its own $HOME.
    mgr = _manager(tmp_path)
    mgr.ensure_system_home()

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [".cache", ".ansible"], ["postgres"])

    home = tmp_path / "system" / "home"
    assert (home / ".cache").is_dir()
    assert (home / ".ansible").is_dir()
    assert (home / ".cache", HOME_UID, HOME_UID, True) in chowned
    assert (home / ".ansible", HOME_UID, HOME_UID, True) in chowned
    assert not (home / "postgres").exists()  # a sidecar dir is never mounted on $HOME
    # the per-env backing dirs — what the pod actually mounts — are provisioned exactly as before
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "home" / ".cache").is_dir()
    assert (base / "home" / ".ansible").is_dir()


def test_ensure_env_leaves_a_present_mountpoint_alone(tmp_path: Path, monkeypatch) -> None:
    # V01 (slice 166): pre-create is create-only, the posture _ensure_chowned_dir takes everywhere
    # — a name an env declares may already hold operator content in the shared home, so a present
    # dir is neither re-chowned nor disturbed. Repairing one is the sweep's job, and only when it
    # is empty.
    mgr = _manager(tmp_path)
    mgr.ensure_system_home()
    home = tmp_path / "system" / "home"
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}", encoding="utf-8")

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [".claude"], [])

    assert (home / ".claude") not in [path for path, *_ in chowned]
    assert (home / ".claude" / "settings.json").read_text(encoding="utf-8") == "{}"


def test_ensure_env_tolerates_an_uncreatable_mountpoint(tmp_path: Path) -> None:
    # V05 (slice 166): the shared home is writable by every env pod, so a name a manifest declares
    # can already be taken by something mkdir refuses — a broken symlink slips past the existence
    # guard and raises FileExistsError. It is logged and the bring-up carries on: the raise would
    # reach _bring_up's catch-all and fail EVERY env's bring-up, not just the one that declared the
    # name.
    mgr = _manager(tmp_path)
    mgr.ensure_system_home()
    home = tmp_path / "system" / "home"
    (home / ".ansible").symlink_to(tmp_path / "missing")
    assert not (home / ".ansible").exists()  # broken — exists() follows the link

    mgr.ensure_env("env-1", [".ansible", ".cache"], ["postgres"])  # no raise

    # the bad name costs only its own mountpoint; every other dir is provisioned as usual
    assert (home / ".cache").is_dir()
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "home" / ".ansible").is_dir()
    assert (base / "home" / ".cache").is_dir()
    assert (base / "sidecars" / "postgres").is_dir()


def test_ensure_system_home_reowns_empty_root_owned_dirs(tmp_path: Path, monkeypatch) -> None:
    # V02 (slice 166): the reconciling chown reaches one level down. An EMPTY root-owned top-level
    # dir is the kubelet-stub signature — the mountpoint an earlier pod's overlay left behind — so
    # the next create/start/reset of ANY env re-owns it and repairs the shared home for every env
    # at once. No new call site: _bring_up's existing ensure_system_home call is the trigger.
    mgr = _manager(tmp_path)
    home = tmp_path / "system" / "home"
    home.mkdir(parents=True)
    stub = home / ".ansible"
    stub.mkdir()
    mine = home / ".cache"
    mine.mkdir()  # empty, but already owned by the home uid — not a stub

    _root_owned(monkeypatch, stub)
    chowned = _chown_spy(monkeypatch)
    mgr.ensure_system_home()

    assert (stub, HOME_UID, HOME_UID, True) in chowned
    assert mine not in [path for path, *_ in chowned]


def test_ensure_system_home_sweep_leaves_root_owned_content_alone(
    tmp_path: Path, monkeypatch
) -> None:
    # V03 (slice 166): empty-only IS the safety argument — no env can write into a root-owned stub,
    # so a root-owned dir that holds something was not the kubelet and must not be silently
    # re-owned. The operator-seeded content (~/.claude and friends) comes through the bring-up with
    # its ownership unchanged.
    mgr = _manager(tmp_path)
    home = tmp_path / "system" / "home"
    home.mkdir(parents=True)
    seeded = home / ".claude"
    seeded.mkdir()
    (seeded / "settings.json").write_text("{}", encoding="utf-8")

    _root_owned(monkeypatch, seeded)
    chowned = _chown_spy(monkeypatch)
    mgr.ensure_system_home()

    touched = [path for path, *_ in chowned]
    assert seeded not in touched
    assert (seeded / "settings.json") not in touched


def test_ensure_system_home_sweep_skips_symlinks_and_files(tmp_path: Path, monkeypatch) -> None:
    # V03 (slice 166): a symlink is not a kubelet stub and chowning through one would re-own a
    # target OUTSIDE the shared home, so it is skipped rather than followed. Top-level files — the
    # claude.ai credential, ~/.claude.json, the tunnel login — are out of the sweep's scope
    # entirely, root-owned or not.
    mgr = _manager(tmp_path)
    home = tmp_path / "system" / "home"
    home.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = home / ".gradle"
    link.symlink_to(outside)
    broken = home / ".npm-global"
    broken.symlink_to(tmp_path / "missing")
    seeded_file = home / ".claude.json"
    seeded_file.write_text("{}", encoding="utf-8")

    _root_owned(monkeypatch, link, broken, seeded_file, outside)
    chowned = _chown_spy(monkeypatch)
    mgr.ensure_system_home()

    assert [path for path, *_ in chowned] == [home]  # only the shared home dir itself


def test_chown_env_work_is_safe_and_recursive(tmp_path: Path) -> None:
    # Without root the chown to the home uid is a no-op for already-owned files (or logged);
    # the call must never raise and must walk the whole work tree incl. the clone.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    checkout = tmp_path / "env" / "envs" / "1" / "work" / "Animals"
    checkout.mkdir(parents=True)
    (checkout / "file.txt").write_text("x", encoding="utf-8")
    mgr.chown_env_work("env-1")  # no raise
    mgr.chown_env_work("missing-env")  # absent work dir → no raise


def test_remove_env(tmp_path: Path) -> None:
    # TS-04-04: remove_env rm -rf's the whole env folder, incl. home/ + sidecars/; idempotent.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache"], ["postgres"])
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "home" / ".cache").is_dir() and (base / "sidecars" / "postgres").is_dir()
    mgr.remove_env("env-1")
    assert not base.exists()
    mgr.remove_env("env-1")  # idempotent


def test_remove_env_removes_metadata_last_then_the_dir(tmp_path: Path) -> None:
    # TS-05-03 (slice 062, D131): a normal env folder with metadata.json plus work/ and sidecar
    # children → all children removed, metadata.json removed, then the empty dir; a missing env_dir
    # is tolerated (idempotent for delete-resume + the sweep).
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache"], ["postgres"])
    base = tmp_path / "env" / "envs" / "1"
    (base / "metadata.json").write_text("{}", encoding="utf-8")
    (base / "work" / "checkout").mkdir(parents=True)
    (base / "sidecars" / "postgres" / "data").write_text("pg", encoding="utf-8")

    mgr.remove_env("env-1")

    assert not base.exists()  # children + metadata.json + the now-empty dir all removed
    mgr.remove_env("env-1")  # missing env_dir tolerated (idempotent)


def test_remove_env_partial_child_failure_raises_keeping_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    # TS-05-02 (slice 062, D131): a non-metadata child whose removal fails (rmtree raises) is NOT
    # swallowed — remove_env raises, and because metadata.json is removed LAST it (and the folder)
    # remain present, so the env stays resumable (no ignore_errors=True).
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache"], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "metadata.json").write_text("{}", encoding="utf-8")
    (base / "work" / "checkout").mkdir(parents=True)

    def boom(_path: Path) -> None:
        raise OSError("rmtree failed")

    monkeypatch.setattr(storage_mod.shutil, "rmtree", boom)

    with pytest.raises(OSError, match="rmtree failed"):
        mgr.remove_env("env-1")

    assert (base / "metadata.json").is_file()  # metadata.json survives (removed last)
    assert base.is_dir()  # the folder is still present → resumable


def test_reset_env_keeps_only_metadata_and_recreates_nothing(tmp_path: Path) -> None:
    # TS-04-03 (CT-08, #84): reset_env clears the env folder down to metadata.json — every child
    # goes, including one no constant in this module names (the wipe iterates the folder rather
    # than re-spelling its layout) and a symlinked one (unlinked, never followed). The folder and
    # the durable identity stay; the shared home is elsewhere and untouched; nothing is recreated
    # (re-provisioning is ensure_env's job on the bring-up that follows).
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache"], ["postgres"])
    mgr.ensure_system_home()
    base = tmp_path / "env" / "envs" / "1"
    (base / "work" / "DesignAssistant").mkdir(parents=True)
    (base / "work" / "DesignAssistant" / "file.txt").write_text("x", encoding="utf-8")
    (base / "metadata.json").write_text("{}", encoding="utf-8")
    (base / "home" / ".cache" / "blob").write_text("c", encoding="utf-8")
    (base / "sidecars" / "postgres" / "data").write_text("pg", encoding="utf-8")
    (base / "state" / "worker.db").write_text("priv", encoding="utf-8")
    (base / "future-subfolder").mkdir()  # a child this module names nowhere
    (base / "loose.txt").write_text("stray", encoding="utf-8")  # …and a plain-file child
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k", encoding="utf-8")
    (base / "escape").symlink_to(outside)
    home_file = tmp_path / "system" / "home" / ".claude.json"
    home_file.write_text("{}", encoding="utf-8")

    mgr.reset_env("env-1")

    assert [p.name for p in base.iterdir()] == ["metadata.json"]  # nothing else, nothing recreated
    assert (base / "metadata.json").read_text(encoding="utf-8") == "{}"  # identity survives
    assert (outside / "keep.txt").is_file()  # the symlink was unlinked, its target left alone
    assert home_file.read_text(encoding="utf-8") == "{}"  # the shared home is untouched


def test_reset_env_child_failure_raises_keeping_metadata(tmp_path: Path, monkeypatch) -> None:
    # A child whose removal fails is NOT swallowed (no ignore_errors, as remove_env): reset_env
    # raises so _bring_up records a failed bring-up, instead of bringing the env back up over
    # content the operator asked to have discarded. metadata.json and the folder are untouched.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [".cache"], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "metadata.json").write_text("{}", encoding="utf-8")

    def boom(_path: Path) -> None:
        raise OSError("rmtree failed")

    monkeypatch.setattr(storage_mod.shutil, "rmtree", boom)

    with pytest.raises(OSError, match="rmtree failed"):
        mgr.reset_env("env-1")

    assert (base / "metadata.json").is_file()
    assert base.is_dir()


# --- slice 044: worker-private state dir lifecycle (TS-06) ------------------------------


def test_state_dir_created_and_chowned_at_create(tmp_path: Path, monkeypatch) -> None:
    # TS-06-01 (slice 080 CT-01): ensure_env provisions <env-id>/state and chowns it to the home
    # uid (observed through the os.chown spy — the state chown no longer routes through
    # _chown_to_home_uid).
    mgr = _manager(tmp_path)
    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [], [])
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "state").is_dir()
    assert (base / "state", HOME_UID, HOME_UID, True) in chowned  # freshly created → chowned


def test_state_dir_rechowned_and_preserved_across_restart(tmp_path: Path, monkeypatch) -> None:
    # TS-06-02 (slice 080 CT-01/CT-04, archive CT-08): a restart bring-up over an ALREADY-PRESENT
    # state dir re-chowns it (the reconciling chown — the create-once behaviour left a root-owned
    # dir, e.g. one the kubelet's DirectoryOrCreate made, unwritable for the worker forever) while
    # its contents survive untouched.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "state" / "worker.db").write_text("priv", encoding="utf-8")

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [], [])  # restart bring-up

    assert (base / "state", HOME_UID, HOME_UID, True) in chowned  # present → STILL re-chowned
    assert (base / "state" / "worker.db").read_text(encoding="utf-8") == "priv"  # preserved


def test_state_dir_chown_reconciles_a_root_owned_dir_it_did_not_create(
    tmp_path: Path, monkeypatch
) -> None:
    # Slice 080 CT-01 (the outage regression test): the state dir already exists before the very
    # first ensure_env — the kubelet's hostPath DirectoryOrCreate created it root:root — and is
    # nonetheless chowned to the home uid on that bring-up.
    mgr = _manager(tmp_path)
    base = tmp_path / "env" / "envs" / "1"
    (base / "state").mkdir(parents=True)  # created behind the controller's back (kubelet)
    chowned = _chown_spy(monkeypatch)

    mgr.ensure_env("env-1", [], [])

    assert (base / "state", HOME_UID, HOME_UID, True) in chowned


def test_state_dir_chown_is_recursive_and_does_not_follow_symlinks(
    tmp_path: Path, monkeypatch
) -> None:
    # Slice 080 CT-04: the reconciling chown walks the state tree (so a root-owned
    # runtime-state.json left by a host-side fix is healed too) and never follows a symlink.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "state" / "runtime-state.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.write_text("x", encoding="utf-8")
    (base / "state" / "link").symlink_to(outside)

    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [], [])  # bring-up over the populated dir

    assert (base / "state" / "runtime-state.json", HOME_UID, HOME_UID, False) in chowned
    assert (base / "state" / "link", HOME_UID, HOME_UID, False) in chowned  # the link itself…
    assert outside not in [path for path, *_ in chowned]  # …never its target


def test_state_dir_chown_tolerates_non_root_and_absent_dir(tmp_path: Path) -> None:
    # Slice 080 CT-03 (#207): the REAL os.chown runs here (no spy) with a FOREIGN home uid, so a
    # non-root runner hits EPERM and genuinely enters _chown_state_tree's `except OSError` — the
    # failure must be logged, not raised, so a bring-up never dies on it; an absent state dir is not
    # an error either. Pinning a foreign uid is what makes the tolerance branch actually run: the
    # earlier version chowned to the runner's own uid 1000, a no-op that never hit the `except`.
    mgr = _foreign_uid_manager(tmp_path)
    mgr.ensure_env("env-1", [], [])  # no raise — the EPERM chown to FOREIGN_UID is logged
    base = tmp_path / "env" / "envs" / "1"
    (base / "state" / "runtime-state.json").write_text("{}", encoding="utf-8")
    mgr.ensure_env("env-1", [], [])  # idempotent: a second bring-up over a present dir, no raise
    mgr._chown_state_tree(tmp_path / "nowhere")  # absent dir → no raise


def test_reset_env_then_ensure_env_rechowns_the_recreated_state_dir(
    tmp_path: Path, monkeypatch
) -> None:
    # Slice 080 CT-05: the reset route (reset_env removes state/ with every other child, then the
    # bring-up's ensure_env recreates it as the root-running controller) ends with state/ owned by
    # the home uid — silently broken under create-once, since the recreated dir already existed by
    # the time ensure_env looked.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "state" / "worker.db").write_text("priv", encoding="utf-8")

    mgr.reset_env("env-1")
    chowned = _chown_spy(monkeypatch)
    mgr.ensure_env("env-1", [], [])  # the reset bring-up's ensure_env

    assert not (base / "state" / "worker.db").exists()  # the reset wiped it
    assert (base / "state", HOME_UID, HOME_UID, True) in chowned  # …and the dir is re-chowned


def test_remove_env_removes_state_dir(tmp_path: Path) -> None:
    # TS-06-04 (CT-08): remove_env rm -rf's the whole env folder, incl. state/ (no storage code
    # change — confirms the existing rm -rf already covers it).
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    base = tmp_path / "env" / "envs" / "1"
    (base / "state" / "worker.db").write_text("priv", encoding="utf-8")
    assert (base / "state").is_dir()
    mgr.remove_env("env-1")
    assert not (base / "state").exists()
    assert not base.exists()


# --- slice 058: nested layout + shared-repo clone pool (TS-03, D122) --------------------


def test_ensure_env_provisions_nested_and_not_flat(tmp_path: Path) -> None:
    # TS-03-01 (CT-17/CT-20/REQ-STATE): the env tree lands under <slug>/envs/<hash>, NOT at the
    # flat <env-id>.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [".cache"], ["postgres"])
    nested = tmp_path / "proj" / "envs" / "a1b2c3"
    assert (nested / "work").is_dir()
    assert (nested / "state").is_dir()
    assert (nested / "home" / ".cache").is_dir()
    assert (nested / "sidecars" / "postgres").is_dir()
    assert not (tmp_path / "proj-a1b2c3").exists()  # never the flat path


def test_reset_env_leaves_shared_clone(tmp_path: Path) -> None:
    # TS-03-02 (CT-07): reset clears only <slug>/envs/<hash>/; the project's shared clone under
    # <slug>/repos/ is a SIBLING of that folder, so the wipe cannot reach it — the load-bearing
    # boundary, since every env of the project mounts that one clone.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    clone = mgr.shared_repo_dir("proj-a1b2c3", "netide-thing")
    (clone / ".git").mkdir(parents=True)
    (clone / "file.txt").write_text("shared", encoding="utf-8")
    (mgr.work_dir("proj-a1b2c3") / "checkout").mkdir(parents=True)

    mgr.reset_env("proj-a1b2c3")

    assert not mgr.work_dir("proj-a1b2c3").exists()  # work wiped
    assert (clone / "file.txt").read_text(encoding="utf-8") == "shared"  # clone survives


def test_remove_env_leaves_shared_clone_parent_and_sibling(tmp_path: Path) -> None:
    # TS-03-03 (CT-08): delete removes only <slug>/envs/<hash>/; the shared repos/, the <slug>/
    # parent, and a sibling env of the same project all survive.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    mgr.ensure_env("proj-b4c5d6", [], [])  # sibling env, same project slug
    clone = mgr.shared_repo_dir("proj-a1b2c3", "netide-thing")
    (clone / ".git").mkdir(parents=True)

    mgr.remove_env("proj-a1b2c3")

    assert not (tmp_path / "proj" / "envs" / "a1b2c3").exists()  # only this env removed
    assert (tmp_path / "proj").is_dir()  # the <slug>/ parent survives
    assert clone.is_dir()  # the shared clone survives
    assert (tmp_path / "proj" / "envs" / "b4c5d6").is_dir()  # the sibling env survives


def test_remove_shadowed_copy_deletes_only_the_target(tmp_path: Path) -> None:
    # TS-03-06 (shadowed): remove_shadowed_copy deletes only work/<location>, leaving siblings.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    work = mgr.work_dir("proj-a1b2c3")
    (work / "Extra" / ".git").mkdir(parents=True)
    (work / "Keep").mkdir(parents=True)

    mgr.remove_shadowed_copy("proj-a1b2c3", "Extra")

    assert not (work / "Extra").exists()
    assert (work / "Keep").exists()  # sibling untouched


def test_remove_shadowed_copy_allows_interior_slash(tmp_path: Path) -> None:
    # TS-09-08 (m4): a multi-segment location a/b (ExtraRepo.path) is accepted and deletes exactly
    # work/a/b.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    work = mgr.work_dir("proj-a1b2c3")
    (work / "a" / "b" / ".git").mkdir(parents=True)

    mgr.remove_shadowed_copy("proj-a1b2c3", "a/b")

    assert not (work / "a" / "b").exists()
    assert (work / "a").is_dir()  # only the b leaf removed


def test_remove_orphaned_shared_repo_deletes_only_the_clone(tmp_path: Path) -> None:
    # TS-03-06 (orphaned): remove_orphaned_shared_repo deletes only repos/<slug>, leaving siblings.
    mgr = _manager(tmp_path)
    gone = mgr.shared_repo_dir("proj-a1b2c3", "gone")
    keep = mgr.shared_repo_dir("proj-a1b2c3", "keep")
    (gone / ".git").mkdir(parents=True)
    (keep / ".git").mkdir(parents=True)

    mgr.remove_orphaned_shared_repo("proj-a1b2c3", "gone")

    assert not gone.exists()
    assert keep.is_dir()  # sibling clone untouched


def test_bounded_delete_refuses_symlink_escape(tmp_path: Path) -> None:
    # TS-09-08 (m4): a location that resolves outside the expected parent (via a symlink) is
    # refused BEFORE any rmtree — the resolve()+is_relative_to guard.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    work = mgr.work_dir("proj-a1b2c3")
    outside = tmp_path / "outside"
    (outside / "precious").mkdir(parents=True)
    (work / "escape").symlink_to(outside)

    with pytest.raises(ValueError, match="not strictly inside"):
        mgr.remove_shadowed_copy("proj-a1b2c3", "escape/precious")

    assert (outside / "precious").exists()  # nothing outside work/ was deleted


def test_bounded_delete_refuses_the_parent_itself(tmp_path: Path) -> None:
    # Defense in depth: a location resolving to the expected parent (e.g. '.') is refused, so the
    # whole work/ (or repos/) root can never be wiped by a stray/empty location.
    mgr = _manager(tmp_path)
    mgr.ensure_env("proj-a1b2c3", [], [])
    (mgr.work_dir("proj-a1b2c3") / "keep").mkdir()
    with pytest.raises(ValueError, match="not strictly inside"):
        mgr.remove_shadowed_copy("proj-a1b2c3", ".")
    assert (mgr.work_dir("proj-a1b2c3") / "keep").exists()  # work/ intact


def test_chown_shared_repo_is_safe_and_recursive(tmp_path: Path) -> None:
    # Without root the chown to the home uid is a logged no-op; the call never raises and walks the
    # whole clone (incl. the repos-nested target, which chown_env_work never reaches).
    mgr = _manager(tmp_path)
    clone = mgr.shared_repo_dir("proj-a1b2c3", "netide-thing")
    (clone / ".git").mkdir(parents=True)
    (clone / "file.txt").write_text("x", encoding="utf-8")
    mgr.chown_shared_repo("proj-a1b2c3", "netide-thing")  # no raise
    mgr.chown_shared_repo("proj-a1b2c3", "absent")  # absent clone → no raise


# --- slice 110 T3: the state/ + work/ chowns SIGNAL failure back to the bring-up ---------


def _raise_oserror(*_args: object, **_kwargs: object) -> None:
    raise OSError("chown denied")


def test_chown_state_tree_signals_failure_on_oserror(tmp_path: Path, monkeypatch) -> None:
    # Slice 110 T3 (CT-04): the reconciling state chown returns False on an OSError instead of only
    # logging, so _bring_up can store a warning. It still must not raise.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])  # creates state/
    state = tmp_path / "env" / "envs" / "1" / "state"
    monkeypatch.setattr(storage_mod.os, "chown", _raise_oserror)
    assert mgr._chown_state_tree(state) is False  # signalled, not raised


def test_chown_state_tree_signals_success_and_treats_absent_as_ok(tmp_path: Path) -> None:
    # The happy path returns True — the tests run as the home uid, so the real chown is a no-op that
    # succeeds — and an absent dir (nothing to chown) is not a failure either.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    state = tmp_path / "env" / "envs" / "1" / "state"
    assert mgr._chown_state_tree(state) is True
    assert mgr._chown_state_tree(tmp_path / "nowhere") is True


def test_chown_env_work_signals_failure_on_oserror(tmp_path: Path, monkeypatch) -> None:
    # Slice 110 T3 (CT-04): the work-tree chown returns False on an OSError, mirroring the state
    # chown; still no raise.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    monkeypatch.setattr(storage_mod.os, "chown", _raise_oserror)
    assert mgr.chown_env_work("env-1") is False


def test_chown_env_work_signals_success_and_treats_absent_as_ok(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [], [])
    assert mgr.chown_env_work("env-1") is True  # real chown no-ops (uid == home uid)
    assert mgr.chown_env_work("missing-env") is True  # absent work tree → not a failure


def test_ensure_env_relays_state_chown_outcome(tmp_path: Path, monkeypatch) -> None:
    # Slice 110 T3: ensure_env relays the state/ chown result (Decision 4) — the only way the
    # private _chown_state_tree's outcome reaches _bring_up. True on a clean chown, False when the
    # state chown hits an OSError. The dir tree is still created either way (idempotent).
    mgr = _manager(tmp_path)
    assert mgr.ensure_env("env-1", [], []) is True
    base = tmp_path / "env" / "envs" / "1"
    assert (base / "state").is_dir() and (base / "work").is_dir()

    monkeypatch.setattr(storage_mod.os, "chown", _raise_oserror)
    assert mgr.ensure_env("env-1", [], []) is False  # state chown failed → relayed as False
