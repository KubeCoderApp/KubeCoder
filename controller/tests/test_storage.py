from __future__ import annotations

from pathlib import Path

from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.storage import StorageManager

from .conftest import SAMPLE_CONFIG


def _manager(tmp_path: Path) -> StorageManager:
    data = {**SAMPLE_CONFIG, "storage": {**SAMPLE_CONFIG["storage"], "zfsMountPath": str(tmp_path)}}
    return StorageManager(ControllerConfig.model_validate(data))


def test_ensure_env_creates_tree(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", ["postgres", "minio"])
    base = tmp_path / "env-1"
    assert (base / "work").is_dir()
    assert (base / "postgres").is_dir()
    assert (base / "minio").is_dir()
    # No per-env claude/ dir any more — the home is shared (D061).
    assert not (base / "claude").exists()


def test_ensure_env_idempotent_preserves_checkout(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [])
    marker = tmp_path / "env-1" / "work" / "repo" / ".git"
    marker.mkdir(parents=True)
    mgr.ensure_env("env-1", [])  # re-running must not wipe an existing checkout
    assert marker.is_dir()


def test_ensure_system_home(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_system_home()
    assert (tmp_path / "system" / "home").is_dir()
    mgr.ensure_system_home()  # idempotent


def test_chown_env_work_is_safe_and_recursive(tmp_path: Path) -> None:
    # Without root the chown to the home uid is a no-op for already-owned files (or logged);
    # the call must never raise and must walk the whole work tree incl. the clone.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [])
    checkout = tmp_path / "env-1" / "work" / "Animals"
    checkout.mkdir(parents=True)
    (checkout / "file.txt").write_text("x", encoding="utf-8")
    mgr.chown_env_work("env-1")  # no raise
    mgr.chown_env_work("missing-env")  # absent work dir → no raise


def test_remove_env(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [])
    mgr.remove_env("env-1")
    assert not (tmp_path / "env-1").exists()
    mgr.remove_env("env-1")  # idempotent


def test_reset_work_wipes_only_work(tmp_path: Path) -> None:
    # TS-03-01 (CT-08): reset_work wipes-and-recreates ONLY work/, leaving metadata.json + the
    # service subfolder + the shared home intact.
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", ["postgres"])
    mgr.ensure_system_home()
    base = tmp_path / "env-1"
    # a checkout file under work/, a sibling metadata.json, a service subfolder file, a home file
    (base / "work" / "DesignAssistant").mkdir(parents=True)
    (base / "work" / "DesignAssistant" / "file.txt").write_text("x", encoding="utf-8")
    (base / "metadata.json").write_text("{}", encoding="utf-8")
    (base / "postgres" / "data").write_text("pg", encoding="utf-8")
    home_file = tmp_path / "system" / "home" / ".claude.json"
    home_file.write_text("{}", encoding="utf-8")

    mgr.reset_work("env-1")

    assert not (base / "work" / "DesignAssistant").exists()  # the work tree was wiped
    assert (base / "work").is_dir()  # work/ recreated (empty)
    assert list((base / "work").iterdir()) == []
    assert (base / "metadata.json").read_text(encoding="utf-8") == "{}"  # identity survives
    assert (base / "postgres" / "data").read_text(encoding="utf-8") == "pg"  # service data survives
    assert home_file.read_text(encoding="utf-8") == "{}"  # the shared home is untouched
