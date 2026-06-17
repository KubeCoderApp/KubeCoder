"""StorageManager — the env's folders on the mounted ZFS share (R9/D046).

The controller mounts the share at ``storage.zfsMountPath`` (e.g. ``/zfs``) and owns each
env's folder tree there: ``<zfs>/<env-id>/{work,claude,<service subfolders>}`` plus
``metadata.json``. (Env pods hostPath-mount the *node* path ``<zfsHostPath>/<env-id>/...``
for the same dirs — D050.) On delete, the whole env folder is removed; the CephFS archive
is kept (R10).

The shared claude.ai identity + tunnel auth live under ``<zfs>/_shared`` — created here so
the first env's pod can mount them (the operator seeds the credential/login once).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from .config import ControllerConfig
from .podcomposer import SHARED_SUBDIR

WORK_DIRNAME = "work"
CLAUDE_DIRNAME = "claude"


class StorageManager:
    def __init__(self, config: ControllerConfig) -> None:
        self._config = config
        self._root = Path(config.storage.zfs_mount_path)

    def env_dir(self, env_id: str) -> Path:
        return self._root / env_id

    def work_dir(self, env_id: str) -> Path:
        return self.env_dir(env_id) / WORK_DIRNAME

    def ensure_shared(self) -> None:
        shared = self._root / SHARED_SUBDIR
        (shared / "tunnel-shared").mkdir(parents=True, exist_ok=True)
        (shared / "claude-shared").mkdir(parents=True, exist_ok=True)

    def ensure_env(self, env_id: str, service_subfolders: list[str]) -> None:
        """Create the env's folder tree (idempotent). Never touches an existing checkout."""
        base = self.env_dir(env_id)
        (base / WORK_DIRNAME).mkdir(parents=True, exist_ok=True)
        (base / CLAUDE_DIRNAME).mkdir(parents=True, exist_ok=True)
        for sub in service_subfolders:
            (base / sub).mkdir(parents=True, exist_ok=True)

    def remove_env(self, env_id: str) -> None:
        """``rm -rf`` the env folder (the CephFS archive is the durable history — R10)."""
        shutil.rmtree(self.env_dir(env_id), ignore_errors=True)
