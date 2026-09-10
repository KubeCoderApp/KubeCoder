"""StorageManager — the env's folders on the mounted ZFS share (R9/D046/D061/D096/D122).

The controller mounts the share at ``storage.zfsMountPath`` (e.g. ``/zfs``) and owns each
project's folder tree there. The pool root holds one **per-project ``<slug>/`` dir** (plus the
``system/`` dir — D061), each nesting env-UNIQUE ``envs/<hash>/`` folders and env-SHARED
``repos/<repo-slug>/`` clones (D122, slice 058)::

    <zfs>/<slug>/envs/<hash>/metadata.json        # durable identity (op, timestamps)
    <zfs>/<slug>/envs/<hash>/work/...             # the cloned checkout (mounted at /work)
    <zfs>/<slug>/envs/<hash>/home/<dir>/...       # one dir per per-env persistent home overlay
    <zfs>/<slug>/envs/<hash>/sidecars/<subfolder> # each catalog service's persistent data (D096)
    <zfs>/<slug>/envs/<hash>/state                # worker-private state (D099 / slice 044)
    <zfs>/<slug>/repos/<repo-slug>/...            # one shared clone per shared-repo URL (D122)

``<slug>, <hash>`` is exactly ``naming.split_env_id(env_id)``; the env-id (the k8s
object/label/DNS name) is UNCHANGED — only the on-disk path nests. Every ``env_dir`` derivation
routes through :func:`layout.env_rel_path` so provisioned + mounted dirs cannot drift (CT-20).

A shared clone (``repos/<repo-slug>``) is a **project** resource: it is cloned once and mounted
into every env of the project, so a reset (clears only the children of ``envs/<hash>/``) and a
delete (removes only ``envs/<hash>/``, never the ``<slug>/`` parent or ``repos/``) leave it intact
by construction (CT-07/CT-08).

``state/`` is the worker's private state directory (D099 / slice 044): the controller owns its
*lifecycle* — created on every bring-up (its contents preserved, so a restart keeps the worker's
sessions) with its ownership **reconciled** to the home uid each time (slice 080), removed on reset
with every other child (:meth:`reset_env`) and on delete with the env folder — and **writes
nothing** inside it. The one thing it reads there is the worker's session registry, and only for an
env whose worker cannot answer (``MetadataStore.read_session_registry``, D099 as narrowed) — no
read of it lives in THIS module, whose only reach inside the dir is the ownership reconcile above
(:meth:`_chown_state_tree`, which walks the tree but touches no *contents*). Env pods
hostPath-mount the *node* paths
``<zfsHostPath>/<slug>/envs/<hash>/{work, home/*, sidecars/*, state}`` — D050; the dev container
mounts ``state`` at ``/var/lib/kubecoder-worker``. On delete, the whole env folder is removed.

There is **no per-env ``claude/`` dir and no ``_shared`` dirs** any more (D061): the
claude.ai identity, ``~/.claude``, and ``~/.claude.json`` all live in the single shared ZFS
home at ``<zfs>/system/home`` (mounted at ``/home/<user>`` on every env pod). The home is
created here so the first env's pod can mount it; the operator seeds the credential/login
into it once. Every env's home-overlay **mountpoints** are pre-created and reconciled there
too, so a pod's overlay mount leaves no root-owned stub in the home every OTHER env shares
(slice 166).
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from . import layout
from .config import ControllerConfig
from .metadata import METADATA_FILENAME
from .podcomposer import SIDECARS_SUBDIR

logger = logging.getLogger(__name__)

WORK_DIRNAME = "work"
# The per-env ``home/`` parent under which each persistent home-overlay backing dir lives
# (``<env-id>/home/<dir>``). NOT ``config.HOME_SUBDIR``, which names the *shared system* home
# at ``<zfs>/system/home`` — a different concept (D096).
ENV_HOME_SUBDIR = "home"


class RepoPathEscape(ValueError):
    """A bounded dead-weight delete target does not resolve strictly inside its expected parent
    (a crafted/symlinked ``location`` escaping ``work/`` or ``repos/``). A ``ValueError`` subclass
    so the storage guard reads as a value error, but a distinct type the EP-01 cleanup service
    catches to map to a clean ``409`` (a state conflict — the on-disk symlink state — not a 500)."""


class StorageManager:
    def __init__(self, config: ControllerConfig) -> None:
        self._config = config
        self._root = Path(config.storage.zfs_mount_path)

    def env_dir(self, env_id: str) -> Path:
        return self._root / layout.env_rel_path(env_id)

    def work_dir(self, env_id: str) -> Path:
        return self.env_dir(env_id) / WORK_DIRNAME

    # --- shared-repo clone pool (D122, slice 058) --------------------------------------

    def shared_repos_root(self, env_id: str) -> Path:
        """The project's shared-clone root ``<slug>/repos`` (sibling of ``envs/``)."""
        return self._root / layout.repos_rel_path(env_id)

    def shared_repo_dir(self, env_id: str, repo_slug: str) -> Path:
        """One shared clone ``<slug>/repos/<repo-slug>`` — the clone target + mount source."""
        return self._root / layout.shared_repo_rel_path(env_id, repo_slug)

    def chown_shared_repo(self, env_id: str, repo_slug: str) -> None:
        """Recursively chown a freshly-cloned shared clone to the home uid so the env pod (running
        as that uid) can write it. NOT :meth:`chown_env_work`, which only walks ``envs/<hash>/work``
        and never reaches ``repos/`` — a shared clone lives outside ``work/`` (D122). Tolerates a
        non-root controller (logs instead of failing) so tests don't need root."""
        uid = self._config.storage.home_uid
        clone = self.shared_repo_dir(env_id, repo_slug)
        if not clone.exists():
            return
        try:
            os.chown(clone, uid, uid)
            for path in clone.rglob("*"):
                os.chown(path, uid, uid, follow_symlinks=False)
        except OSError as exc:
            logger.warning("chown of shared clone %s to uid %d failed: %s", clone, uid, exc)

    def remove_shadowed_copy(self, env_id: str, location: str) -> None:
        """Delete a shadowed checkout at ``<slug>/envs/<hash>/work/<location>`` (EP-01).
        ``location`` is a contract-validated ``ExtraRepo.path`` (relative, traversal-free, interior
        ``/`` allowed). The resolve()+is_relative_to guard still runs BEFORE any rmtree as defence
        in depth over the delete primitive — it asserts the target stays within this env's ``work/``
        so a symlink in the tree cannot redirect the delete outside it (m4)."""
        self._bounded_rmtree(self.work_dir(env_id), location)

    def remove_orphaned_shared_repo(self, env_id: str, location: str) -> None:
        """Delete an orphaned shared clone at ``<slug>/repos/<location>`` (EP-01). Same
        resolve()+is_relative_to symlink-escape guard as :meth:`remove_shadowed_copy`, bounding the
        delete within the project's ``repos/`` (m4)."""
        self._bounded_rmtree(self.shared_repos_root(env_id), location)

    @staticmethod
    def _bounded_rmtree(expected_parent: Path, location: str) -> None:
        """``rmtree`` ``expected_parent/location`` only after proving it resolves **strictly
        inside** ``expected_parent`` (symlink-escape guard, m4). Rejects a target that escapes OR
        that resolves to ``expected_parent`` itself (so a ``.``/empty location can never wipe the
        whole ``work/`` or ``repos/`` root). ``ignore_errors`` tolerates a path a concurrent op
        already removed."""
        parent = expected_parent.resolve()
        resolved = (expected_parent / location).resolve()
        if resolved == parent or not resolved.is_relative_to(parent):
            raise RepoPathEscape(
                f"refusing to delete {location!r}: not strictly inside {expected_parent}"
            )
        shutil.rmtree(resolved, ignore_errors=True)

    def ensure_system_home(self) -> None:
        """Create the shared ZFS home ``<zfs>/system/home`` (idempotent) and reconcile the
        directory's ownership to the home uid. The operator seeds the claude.ai credential,
        ``~/.claude.json`` (MCP config), and the tunnel login into it once; every env pod then
        mounts it at ``/home/<user>``.

        The chown is **reconciling** (every bring-up, not create-once) and **top-directory-only**
        (non-recursive), the same posture :meth:`_chown_state_tree` takes for ``state/`` but
        without its recursion. The pod's hostPath mount is ``DirectoryOrCreate``, so the kubelet
        can create the dir ``root:root`` ahead of the controller; a create-once chown would never
        repair that, and the env (running as the home uid) then cannot create files in a root-owned
        755 dir — the first env's ``github-auth`` step's ``git config --global`` fails EACCES and
        setup never completes (#302). It must **not** recurse into the operator-seeded content the
        dir holds (claude.ai credential, ``~/.claude.json``, dotfiles), which a recursive chown
        would re-own. Tolerates a non-root controller (:meth:`_chown_to_home_uid` logs instead of
        raising) so tests don't need root.

        The reconcile reaches exactly one level down, to the **empty root-owned top-level
        directories** :meth:`_reown_stub_mountpoints` sweeps — the home-overlay mountpoints an
        earlier pod's kubelet left behind (D096, slice 166)."""
        home = Path(self._config.storage.home_mount_path)
        home.mkdir(parents=True, exist_ok=True)
        self._chown_to_home_uid(home)
        self._reown_stub_mountpoints(home)

    def _reown_stub_mountpoints(self, home: Path) -> None:
        """Chown every **empty, root-owned, real directory** directly under the shared home to the
        home uid — repairing a home-overlay mountpoint the kubelet materialised ``root:root`` for
        an env that declared it, which every env that does NOT declare it then meets as an
        unwritable dir on its own ``$HOME`` (slice 166; ``.ansible`` broke ansible under
        ``cexec iac``). :meth:`ensure_env` pre-creates the mountpoints an env is about to overlay,
        so this sweep is what repairs the stubs earlier pods left and the names pre-create found
        already taken.

        The predicate is the kubelet-stub signature and nothing wider, because everything else
        under this dir is operator-seeded (``~/.claude``, ``~/.claude.json``, the claude.ai
        credential, the tunnel login, the dotfiles):

        - **empty** — no env can write into a root-owned stub, so a root-owned dir with content
          was not the kubelet and must not be silently re-owned;
        - **not a symlink** — a symlink is not a stub, and chowning through one would re-own a
          target outside the shared home, so it is skipped rather than followed;
        - **a directory** — a top-level file is out of scope entirely.

        The controller sees these dirs through its own ``/zfs`` mount, never a running env's
        overlay content, so an env's populated overlay cannot read as an empty stub here."""
        for entry in home.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if os.lstat(entry).st_uid != 0:
                continue
            if any(entry.iterdir()):
                continue
            self._chown_to_home_uid(entry)

    def ensure_env(
        self,
        env_id: str,
        persistent_overlay_dirs: list[str],
        service_subfolders: list[str],
    ) -> bool:
        """Create the env's folder tree (idempotent). Never touches an existing checkout.

        Provisions ``work/``, the worker-private ``state/`` (D099 / slice 044), one
        ``home/<dir>`` per persistent home overlay (D096), and one ``sidecars/<subfolder>`` per
        catalog service. Each persistent overlay also gets its **mountpoint** pre-created in the
        shared home (:meth:`_ensure_home_mountpoint`) — the backing dir is what the pod mounts,
        the mountpoint is where it lands.

        A *freshly* created **overlay/sidecar** dir is chowned to the home uid so the env (or a
        sidecar that runs as that uid, e.g. opensearch/minio) can write it; an already-present one
        is left untouched so a service that re-owns its data dir as a different uid (e.g.
        postgres' root entrypoint dropping to the postgres user) isn't disturbed on a restart, and
        a persistent overlay's contents survive (D096 / CT-07).

        ``state/`` is the exception: its ownership is **reconciled on every bring-up**
        (:meth:`_chown_state_tree`, like ``work/``'s :meth:`chown_env_work`) because the dir can be
        created root-owned behind the controller's back. Its *contents* are still never touched, so
        a restart preserves them (D099 / CT-08).

        Returns whether the ``state/`` reconciling chown succeeded — ``False`` on an ``OSError``
        (logged, never raised), so ``_bring_up`` can store a warning naming the Start/Reset remedy
        for a chown that left ``state/`` root-owned (slice 110 T3). The overlay/sidecar chowns are
        best-effort and are NOT reflected in the return (Decision 4 scope)."""
        base = self.env_dir(env_id)
        (base / WORK_DIRNAME).mkdir(parents=True, exist_ok=True)
        # The worker-private state dir is unconditional (not tied to overlay/sidecar lists). Its
        # contents survive a restart bring-up (D099 / slice 044, CT-08); its ownership is
        # reconciled every bring-up (slice 080) — NOT create-once, which left a root-owned dir
        # unwritable for the worker forever.
        state = base / layout.STATE_DIRNAME
        state.mkdir(parents=True, exist_ok=True)
        state_chown_ok = self._chown_state_tree(state)
        home = Path(self._config.storage.home_mount_path)
        for dirname in persistent_overlay_dirs:
            self._ensure_chowned_dir(base / ENV_HOME_SUBDIR / dirname)
            self._ensure_home_mountpoint(home / dirname)
        for sub in service_subfolders:
            self._ensure_chowned_dir(base / SIDECARS_SUBDIR / sub)
        return state_chown_ok

    def _ensure_home_mountpoint(self, path: Path) -> None:
        """Pre-create the shared-home mountpoint ``<zfs>/system/home/<dir>`` the pod overlays at
        ``$HOME/<dir>``, so the kubelet mounts over an existing directory and leaves its ownership
        alone instead of materialising a ``root:root`` stub every OTHER env then meets on its own
        ``$HOME`` (slice 166). ``dir`` is a single path segment by validation — it must derive the
        DNS-1123 volume name ``home-<dir.lstrip('.')>`` — so the mountpoint cannot land outside the
        shared home.

        Create-only, exactly as :meth:`_ensure_chowned_dir` is everywhere else: a name an env
        declares may already hold operator content here, and repairing an already-present one is
        :meth:`_reown_stub_mountpoints`' job, and only when it is empty.

        A failure is logged and the bring-up carries on. Unlike the per-env dirs ``ensure_env``
        provisions alongside it, the shared home is operator-seeded by hand and writable by every
        env pod, so a name a manifest declares can already be taken by something ``mkdir`` refuses
        — a broken symlink slips past the existence guard and raises ``FileExistsError``, which
        reaches ``_bring_up``'s catch-all and fails EVERY env's bring-up, not just the one that
        declared the name. The tolerance is scoped to the shared home: a failure creating a per-env
        ``home/<dir>`` or ``sidecars/<sub>`` is a real provisioning failure and still raises."""
        try:
            self._ensure_chowned_dir(path)
        except OSError as exc:
            logger.warning("creating home-overlay mountpoint %s failed: %s", path, exc)

    def _ensure_chowned_dir(self, path: Path) -> None:
        """Create ``path`` (and parents) if absent, chowning ONLY a freshly-created dir to the
        home uid — leaving an already-present dir (and its content/ownership) untouched. Serves
        the home overlays and the sidecar data dirs, whose create-once semantics are deliberate
        (D096 / CT-07); ``state/`` is reconciled instead (:meth:`_chown_state_tree`)."""
        if not path.exists():
            path.mkdir(parents=True)
            self._chown_to_home_uid(path)

    def _chown_state_tree(self, state: Path) -> bool:
        """Chown the worker-private ``state/`` tree to the home uid — **reconciling**: run on every
        bring-up, whether or not this call created the dir (slice 080).

        The dir gets created root-owned behind the controller's back — the pod's hostPath mount is
        ``DirectoryOrCreate`` (the kubelet creates it as root if the pod wins the race), and on a
        reset (which removed it with every other child) it is this same ``ensure_env``, running as
        the root controller, that recreates it a step earlier. The worker runs as the home uid, so
        a root-owned ``state/`` makes its registry write fail EACCES and ``session create`` 500
        forever — and a create-once chown never repaired it. Recursive (so a root-owned
        ``runtime-state.json`` is healed too) and never follows symlinks, exactly like
        :meth:`chown_env_work`; tolerates a non-root controller (logs instead of failing) so tests
        don't need root.

        Returns whether the chown succeeded — ``False`` on an ``OSError`` (still logged, never
        raised), so ``_bring_up`` can store a warning; ``True`` on a clean chown or an absent dir
        (slice 110 T3)."""
        uid = self._config.storage.home_uid
        if not state.exists():
            return True
        try:
            os.chown(state, uid, uid)
            for path in state.rglob("*"):
                os.chown(path, uid, uid, follow_symlinks=False)
        except OSError as exc:
            logger.warning("chown of state dir %s to uid %d failed: %s", state, uid, exc)
            return False
        return True

    def chown_env_work(self, env_id: str) -> bool:
        """Chown the env's ``work`` tree (incl. the cloned repos) to the home uid.

        The controller runs as root, so the folders it creates and the repos it clones are
        root-owned — but the env pod runs as the home uid (D056/D061) and must write under
        ``/work`` (the worker's ``/work/.kubecoder`` state + the Claude ``SessionStart`` hook,
        and Claude editing the checkout). Idempotent; called at the end of each bring-up.
        Tolerates a non-root controller (logs instead of failing) so tests don't need root.

        Returns whether the chown succeeded — ``False`` on an ``OSError`` (logged, not raised),
        ``True`` on a clean chown or an absent work tree — so ``_bring_up`` can store a warning,
        mirroring :meth:`_chown_state_tree` (slice 110 T3)."""
        uid = self._config.storage.home_uid
        work = self.work_dir(env_id)
        if not work.exists():
            return True
        try:
            os.chown(work, uid, uid)
            for path in work.rglob("*"):
                os.chown(path, uid, uid, follow_symlinks=False)
        except OSError as exc:
            logger.warning("chown of env %s work tree to uid %d failed: %s", env_id, uid, exc)
            return False
        return True

    def _chown_to_home_uid(self, path: Path) -> None:
        """Chown ``path`` to the home uid, tolerating a non-root controller (tests/dev) the
        same way :meth:`chown_env_work` does — log instead of raising."""
        uid = self._config.storage.home_uid
        try:
            os.chown(path, uid, uid)
        except OSError as exc:
            logger.warning("chown of %s to uid %d failed: %s", path, uid, exc)

    def reset_env(self, env_id: str) -> None:
        """Clear the env's folder down to ``metadata.json`` — a reset is a clean re-provision, so
        everything else under ``<zfs>/<slug>/envs/<hash>`` goes: the checkout (``work/``), the
        worker-private ``state/`` (D099), the per-env persistent home overlays (``home/``) and the
        sidecar data folders (``sidecars/``). Only the durable identity survives; the shared home
        at ``<zfs>/system/home`` is elsewhere entirely (D061) and never in reach.

        Nothing is recreated here: the bring-up's :meth:`ensure_env` re-provisions exactly the dirs
        the freshly-read manifest asks for, so a subfolder the manifest no longer declares does not
        come back.

        **Layout-agnostic**: it iterates the folder :func:`layout.env_rel_path` derives, naming no
        child of it — a future subfolder is discarded without an edit here. The project's shared
        clones sit in the ``repos/`` **sibling** of that folder (D122), out of reach by
        construction: a reset must never touch a resource every env of the project shares.

        A child that cannot be removed **raises** — the call runs inside ``_bring_up``'s
        error-protected region, so the failure is recorded as a failed bring-up rather than the env
        coming back up over content the operator asked to have discarded."""
        self._remove_children_except_metadata(self.env_dir(env_id))
        logger.info("reset env %s: cleared its folder down to metadata.json", env_id)

    def remove_env(self, env_id: str) -> None:
        """Durably remove the env folder (the shared home is untouched — it is durable ZFS),
        removing ``metadata.json`` **last** (slice 062, D131).

        Every other child goes first, and a failed removal raises
        (:meth:`_remove_children_except_metadata`), so teardown records it as an error and (because
        ``metadata.json`` is still present) the env stays resumable. Only once the folder is
        otherwise empty is ``metadata.json`` unlinked and the directory removed, so a crash
        mid-removal always leaves either ``metadata.json`` (delete-resume) or a metadata-less
        remnant (the orphan sweep reaps it). Tolerates a missing folder, so it is idempotent for
        delete-resume and reused by the sweep on a metadata-less orphan (which just falls through
        the metadata step)."""
        env_dir = self.env_dir(env_id)
        if not env_dir.exists():
            return
        self._remove_children_except_metadata(env_dir)
        metadata_file = env_dir / METADATA_FILENAME
        if metadata_file.exists():
            metadata_file.unlink()
        env_dir.rmdir()

    @staticmethod
    def _remove_children_except_metadata(env_dir: Path) -> None:
        """Remove every child of the env folder but ``metadata.json``, **without**
        ``ignore_errors`` — a failed removal raises, so neither caller reports success over content
        it left behind. A symlinked dir is unlinked, never followed. Shared by :meth:`reset_env`
        (which stops here, keeping the folder and the identity file) and :meth:`remove_env` (which
        goes on to remove ``metadata.json`` last, then the folder)."""
        for child in env_dir.iterdir():
            if child.name == METADATA_FILENAME:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
