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


def test_remove_env(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.ensure_env("env-1", [])
    mgr.remove_env("env-1")
    assert not (tmp_path / "env-1").exists()
    mgr.remove_env("env-1")  # idempotent
