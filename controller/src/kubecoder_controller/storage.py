"""StorageManager — the env's folders on the mounted ZFS share (R9/D046/D061).

The controller mounts the share at ``storage.zfsMountPath`` (e.g. ``/zfs``) and owns each
env's folder tree there: ``<zfs>/<env-id>/{work,<service subfolders>}`` plus
``metadata.json``. (Env pods hostPath-mount the *node* path ``<zfsHostPath>/<env-id>/work``
for ``/work`` — D050.) On delete, the whole env folder is removed.

There is **no per-env ``claude/`` dir and no ``_shared`` dirs** any more (D061): the
claude.ai identity, ``~/.claude``, and ``~/.claude.json`` all live in the single shared ZFS
home at ``<zfs>/system/home`` (mounted at ``/home/<user>`` on every env pod). The home is
created here so the first env's pod can mount it; the operator seeds the credential/login
into it once.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from .config import ControllerConfig

logger = logging.getLogger(__name__)

WORK_DIRNAME = "work"


class StorageManager:
    def __init__(self, config: ControllerConfig) -> None:
        self._config = config
        self._root = Path(config.storage.zfs_mount_path)

    def env_dir(self, env_id: str) -> Path:
        return self._root / env_id

    def work_dir(self, env_id: str) -> Path:
        return self.env_dir(env_id) / WORK_DIRNAME

    def ensure_system_home(self) -> None:
        """Create the shared ZFS home ``<zfs>/system/home`` (idempotent). The operator
        seeds the claude.ai credential, ``~/.claude.json`` (MCP config), and the tunnel
        login into it once; every env pod then mounts it at ``/home/<user>``."""
        Path(self._config.storage.home_mount_path).mkdir(parents=True, exist_ok=True)

    def ensure_env(self, env_id: str, service_subfolders: list[str]) -> None:
        """Create the env's folder tree (idempotent). Never touches an existing checkout.

        A *freshly* created service subfolder is chowned to the home uid so a sidecar that
        runs as that uid (e.g. opensearch/minio) can write its data dir; an already-present
        subfolder is left untouched so a service that re-owns its data dir as a different uid
        (e.g. postgres' root entrypoint dropping to the postgres user) isn't disturbed on a
        restart."""
        base = self.env_dir(env_id)
        (base / WORK_DIRNAME).mkdir(parents=True, exist_ok=True)
        for sub in service_subfolders:
            path = base / sub
            if not path.exists():
                path.mkdir(parents=True)
                self._chown_to_home_uid(path)

    def chown_env_work(self, env_id: str) -> None:
        """Chown the env's ``work`` tree (incl. the cloned repos) to the home uid.

        The controller runs as root, so the folders it creates and the repos it clones are
        root-owned — but the env pod runs as the home uid (D056/D061) and must write under
        ``/work`` (the worker's ``/work/.kubecoder`` state + the Claude ``SessionStart`` hook,
        and Claude editing the checkout). Idempotent; called at the end of each bring-up.
        Tolerates a non-root controller (logs instead of failing) so tests don't need root."""
        uid = self._config.storage.home_uid
        work = self.work_dir(env_id)
        if not work.exists():
            return
        try:
            os.chown(work, uid, uid)
            for path in work.rglob("*"):
                os.chown(path, uid, uid, follow_symlinks=False)
        except OSError as exc:
            logger.warning("chown of env %s work tree to uid %d failed: %s", env_id, uid, exc)

    def _chown_to_home_uid(self, path: Path) -> None:
        """Chown ``path`` to the home uid, tolerating a non-root controller (tests/dev) the
        same way :meth:`chown_env_work` does — log instead of raising."""
        uid = self._config.storage.home_uid
        try:
            os.chown(path, uid, uid)
        except OSError as exc:
            logger.warning("chown of %s to uid %d failed: %s", path, uid, exc)

    def reset_work(self, env_id: str) -> None:
        """Wipe-and-recreate ONLY ``<zfs>/<env-id>/work`` — the env's working tree (its
        checkouts). The env's ``metadata.json`` (durable identity), the service-data
        subfolders (siblings of ``work/``), and the shared home at ``<zfs>/system/home``
        (elsewhere) are all left intact. Distinct from :meth:`remove_env`, which removes the
        whole env folder; a reset rebuilds the checkout under the same env-id (slice 030)."""
        work = self.work_dir(env_id)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        logger.info("wiped work tree for env %s", env_id)

    def remove_env(self, env_id: str) -> None:
        """``rm -rf`` the env folder (the shared home is untouched — it is durable ZFS)."""
        shutil.rmtree(self.env_dir(env_id), ignore_errors=True)
