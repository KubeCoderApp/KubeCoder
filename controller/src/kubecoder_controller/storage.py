"""StorageManager — the env's folders on the mounted ZFS share (R9/D046/D061/D096).

The controller mounts the share at ``storage.zfsMountPath`` (e.g. ``/zfs``) and owns each
env's folder tree there::

    <zfs>/<env-id>/metadata.json        # durable identity (op, timestamps)
    <zfs>/<env-id>/work/...             # the cloned checkout (mounted at /work)
    <zfs>/<env-id>/home/<dir>/...       # one dir per per-env persistent home overlay (D096)
    <zfs>/<env-id>/sidecars/<subfolder> # each catalog service's persistent data (D096)
    <zfs>/<env-id>/state                # worker-private state (D099 / slice 044)

``state/`` is the worker's private state directory (D099 / slice 044): the controller owns its
*lifecycle* — created + chowned (uid 1000) at create via the create-once primitive (so a restart
preserves it), wiped on reset (:meth:`reset_state`), removed on delete with the env folder — but
never reads or writes its *contents*. Env pods hostPath-mount the *node* paths
``<zfsHostPath>/<env-id>/{work, home/*, sidecars/*, state}`` — D050; the dev container mounts
``state`` at ``/var/lib/kubecoder-worker``. On delete, the whole env folder is removed.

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
from .metadata import METADATA_FILENAME
from .podcomposer import SIDECARS_SUBDIR

logger = logging.getLogger(__name__)

WORK_DIRNAME = "work"
# The per-env ``home/`` parent under which each persistent home-overlay backing dir lives
# (``<env-id>/home/<dir>``). NOT ``config.HOME_SUBDIR``, which names the *shared system* home
# at ``<zfs>/system/home`` — a different concept (D096).
ENV_HOME_SUBDIR = "home"
# The worker's private state dir (``<env-id>/state``), hostPath-mounted at
# ``/var/lib/kubecoder-worker`` on the dev container (D099 / slice 044). The controller owns its
# lifecycle but never reads/writes its contents.
STATE_DIRNAME = "state"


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

    def ensure_env(
        self,
        env_id: str,
        persistent_overlay_dirs: list[str],
        service_subfolders: list[str],
    ) -> None:
        """Create the env's folder tree (idempotent). Never touches an existing checkout.

        Provisions ``work/``, the worker-private ``state/`` (D099 / slice 044), one
        ``home/<dir>`` per persistent home overlay (D096), and one ``sidecars/<subfolder>`` per
        catalog service. A *freshly* created overlay/sidecar/state dir is chowned to the home uid
        so the env (or a sidecar that runs as that uid, e.g. opensearch/minio) can write it; an
        already-present dir is left untouched so a service that re-owns its data dir as a
        different uid (e.g. postgres' root entrypoint dropping to the postgres user) isn't
        disturbed on a restart, and a persistent overlay's / the worker state's contents survive
        (CT-07/CT-08)."""
        base = self.env_dir(env_id)
        (base / WORK_DIRNAME).mkdir(parents=True, exist_ok=True)
        # The worker-private state dir is unconditional (not tied to overlay/sidecar lists);
        # create-once + chown so a restart bring-up preserves it (D099 / slice 044, CT-08).
        self._ensure_chowned_dir(base / STATE_DIRNAME)
        for dirname in persistent_overlay_dirs:
            self._ensure_chowned_dir(base / ENV_HOME_SUBDIR / dirname)
        for sub in service_subfolders:
            self._ensure_chowned_dir(base / SIDECARS_SUBDIR / sub)

    def _ensure_chowned_dir(self, path: Path) -> None:
        """Create ``path`` (and parents) if absent, chowning ONLY a freshly-created dir to the
        home uid — leaving an already-present dir (and its content/ownership) untouched."""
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
        checkouts). The env's ``metadata.json`` (durable identity), the per-env persistent home
        overlays (``home/``), the service-data subfolders (``sidecars/``) — all siblings of
        ``work/`` — and the shared home at ``<zfs>/system/home`` (elsewhere) are left intact
        (D090/D096). Distinct from :meth:`remove_env`, which removes the whole env folder; a
        reset rebuilds the checkout under the same env-id (slice 030)."""
        work = self.work_dir(env_id)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        logger.info("wiped work tree for env %s", env_id)

    def reset_state(self, env_id: str) -> None:
        """Wipe-and-recreate ONLY ``<zfs>/<env-id>/state`` — the worker's private state dir (D099
        / slice 044). A reset rebuilds the env under the same env-id, so the worker's private
        state starts fresh; the subsequent ``ensure_env`` re-chowns the recreated dir. Sibling of
        :meth:`reset_work` (which keeps its 'ONLY work/' contract). The controller never reads or
        writes the dir's contents."""
        state = self.env_dir(env_id) / STATE_DIRNAME
        shutil.rmtree(state, ignore_errors=True)
        state.mkdir(parents=True, exist_ok=True)
        logger.info("wiped state dir for env %s", env_id)

    def remove_env(self, env_id: str) -> None:
        """Durably remove the env folder (the shared home is untouched — it is durable ZFS),
        removing ``metadata.json`` **last** (slice 062, D131).

        Every child except ``metadata.json`` is removed **without** ``ignore_errors`` — a partial
        removal raises, so teardown records it as an error and (because ``metadata.json`` is still
        present) the env stays resumable. Only once the folder is otherwise empty is
        ``metadata.json`` unlinked and the directory removed, so a crash mid-removal always leaves
        either ``metadata.json`` (delete-resume) or a metadata-less remnant (the orphan sweep
        reaps it). Tolerates a missing folder, so it is idempotent for delete-resume and reused by
        the sweep on a metadata-less orphan (which just falls through the metadata step)."""
        env_dir = self.env_dir(env_id)
        if not env_dir.exists():
            return
        for child in env_dir.iterdir():
            if child.name == METADATA_FILENAME:
                continue  # removed last, below
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)  # raises on failure — NOT swallowed
            else:
                child.unlink()
        metadata_file = env_dir / METADATA_FILENAME
        if metadata_file.exists():
            metadata_file.unlink()
        env_dir.rmdir()
