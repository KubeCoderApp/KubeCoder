"""An environment's ``/work`` as its dev container sees it, translated onto the share (slice 245).

The env file surface addresses a file by the absolute path a process in the env's dev container
would use, and reaches it straight on the share the controller mounts — never through the pod or
its worker, so a stopped env answers the same as a running one. :class:`PodView` holds the mounts
the pod gets over ``/work``: the env's own ``work/`` folder at :data:`podcomposer.WORK_MOUNT_PATH`,
and each shared repo (D122) overmounted at :func:`podcomposer.shared_repo_mount_path` over its
clone. The set comes from pod composition's own :func:`podcomposer.normalized_shared_repos` and the
host folders from :class:`~kubecoder_controller.storage.StorageManager`'s layout helpers, so a path
here names the bytes the pod sees at it. Where mounts nest, the deepest wins.

The shared-repo set is read off the env's on-disk manifest the way the env projection reads it
(``EnvironmentStore._load_manifest``): none in recovery mode (D205), whose pod mounts none; none
when the file is absent, whose default manifest declares none; and unknown — a refusal, never a
guess — when the file is present but invalid. A manifest edited after the pod came up is followed
as edited, as the projection follows it (D045).

Two phases keep a path inside the directories it maps to. :meth:`PodView.resolve` follows symbolic
links in pod-path space — an absolute target is itself a pod path, a relative one resolves against
the link's own pod directory, and a resolution that leaves ``/work`` is refused — yielding a
link-free pod path. :meth:`PodView.open` then walks that path down from its mount's root one
component at a time with ``O_NOFOLLOW``, so a link a running pod swaps in after the check fails the
call (:class:`PathChanged`) rather than carrying it outside: the controller runs as root over the
whole share. :meth:`PodView.make_dirs` walks the same way while creating what a write needs.
"""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from kubecoder_contracts import EnvMode, Manifest

from .config import ControllerConfig
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
)
from .metadata import EnvMetadata
from .podcomposer import (
    WORK_MOUNT_PATH,
    normalized_shared_repos,
    shared_repo_mount_path,
    validate_shared_repos,
)
from .storage import StorageManager

WORK_ROOT = PurePosixPath(WORK_MOUNT_PATH)
# The kernel's own bound on the links one path resolution follows (ELOOP past it).
MAX_LINKS = 40
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# An lstat failing with one of these names nothing at that path.
_ABSENT_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG)


class OutsideWork(Exception):
    """The path is not absolute, or it — or a link it passes — names something outside ``/work``."""


class PathNotFound(Exception):
    """Nothing exists at the path in the pod's view."""


class LinkLoop(Exception):
    """Resolving the path followed more than :data:`MAX_LINKS` links."""


class PathChanged(Exception):
    """The tree changed between the resolution and the open: a component resolved as a directory
    or as no link is now a link or not a directory. Retrying resolves the new tree."""


class NotADirectory(Exception):
    """A component a write needs as a directory is present but is not one."""


class SharedReposUnknown(Exception):
    """The env's on-disk manifest is present but invalid outside recovery mode, so which shared
    repos its pod mounts — and therefore which directory a path names — is unknown."""


class Kind(Enum):
    DIRECTORY = "directory"
    FILE = "file"  # anything present that is neither a directory nor a link
    LINK = "link"  # an unfollowed link: only ever a final component left unresolved
    MISSING = "missing"


@dataclass(frozen=True)
class Resolved:
    """A link-free absolute pod path under ``/work`` and what is at it."""

    path: PurePosixPath
    kind: Kind


@dataclass(frozen=True)
class Mount:
    pod: PurePosixPath
    host: Path


def _components(path: str) -> list[str]:
    """``path``'s components, last first — so ``pop()`` yields them in order."""
    return [part for part in reversed(path.split("/")) if part not in ("", ".")]


def _is_utf8(name: str) -> bool:
    """Whether a directory entry's name round-trips as text; one that does not cannot be named in
    a request path or a JSON reply."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class PodView:
    def __init__(self, mounts: list[Mount]) -> None:
        # Deepest first, so the first mount containing a path is the one the pod sees there.
        self._mounts = sorted(mounts, key=lambda mount: len(mount.pod.parts), reverse=True)
        self._points = frozenset(mount.pod for mount in mounts)

    def host_path(self, path: PurePosixPath) -> Path:
        """Where the pod path ``path`` (under ``/work``) lies on the share, links unresolved."""
        mount = self._mount_of(path)
        return mount.host.joinpath(*path.relative_to(mount.pod).parts)

    def holds_mount(self, path: PurePosixPath) -> bool:
        """Whether a mount point lies strictly beneath ``path`` — the container runtime creates such
        a directory to mount over, so the pod sees it whether or not ``work/`` holds it yet."""
        return any(point != path and point.is_relative_to(path) for point in self._points)

    def resolve(self, path: str, *, follow_final: bool = True) -> Resolved:
        """Resolve ``path`` as the pod's kernel would, following links in pod-path space.

        ``follow_final=False`` leaves a final link unfollowed (:attr:`Kind.LINK`). A component
        beneath a missing one or beneath a non-directory is :attr:`Kind.MISSING`, and a ``..``
        after such a component is :class:`PathNotFound`. Raises :class:`OutsideWork` for a
        relative path or one whose resolution passes outside ``/work``, :class:`LinkLoop` past
        :data:`MAX_LINKS`."""
        if not path.startswith("/"):
            raise OutsideWork(f"{path!r} is not an absolute path")
        if "\x00" in path:
            raise PathNotFound(path)
        pending = _components(path)
        stack: list[str] = []
        kind = Kind.DIRECTORY
        links = 0
        missing = False
        while pending:
            part = pending.pop()
            if part == "..":
                if missing:
                    raise PathNotFound(path)
                if stack:
                    stack.pop()
                kind = Kind.DIRECTORY
                continue
            stack.append(part)
            current = PurePosixPath("/", *stack)
            if not current.is_relative_to(WORK_ROOT):
                raise OutsideWork(f"{path!r} resolves outside {WORK_MOUNT_PATH}")
            if missing:
                kind = Kind.MISSING
                continue
            if current in self._points:
                kind = Kind.DIRECTORY
                continue
            host = self.host_path(current)
            try:
                st = os.lstat(host)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PathChanged(path) from exc
                if exc.errno not in _ABSENT_ERRNOS:
                    raise
                if self.holds_mount(current):
                    kind = Kind.DIRECTORY
                else:
                    missing, kind = True, Kind.MISSING
                continue
            final = not pending
            if stat.S_ISLNK(st.st_mode) and (follow_final or not final):
                links += 1
                if links > MAX_LINKS:
                    raise LinkLoop(path)
                target = os.readlink(host)
                stack.pop()
                if target.startswith("/"):
                    stack.clear()
                pending.extend(_components(target))
                continue
            if stat.S_ISLNK(st.st_mode):
                kind = Kind.LINK
            elif stat.S_ISDIR(st.st_mode):
                kind = Kind.DIRECTORY
            else:
                kind = Kind.FILE
                missing = not final
        resolved = PurePosixPath("/", *stack)
        if not resolved.is_relative_to(WORK_ROOT):
            raise OutsideWork(f"{path!r} resolves outside {WORK_MOUNT_PATH}")
        return Resolved(resolved, kind)

    def open(self, path: PurePosixPath, flags: int) -> int:
        """Open the link-free pod path ``path`` beneath its mount's root and return the descriptor.

        Every directory on the way opens ``O_DIRECTORY | O_NOFOLLOW`` relative to its parent's
        descriptor, and the last component with ``flags | O_NOFOLLOW``; a mount root itself opens
        as a directory whatever ``flags`` ask. A link or non-directory met on the way is
        :class:`PathChanged`, a missing component :class:`PathNotFound`."""
        mount = self._mount_of(path)
        parts = path.relative_to(mount.pod).parts
        try:
            fd = os.open(mount.host, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except FileNotFoundError as exc:
            raise PathNotFound(str(path)) from exc
        if not parts:
            return fd
        try:
            for part in parts[:-1]:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nxt
            opened = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except FileNotFoundError as exc:
            raise PathNotFound(str(path)) from exc
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PathChanged(str(path)) from exc
            raise
        finally:
            os.close(fd)
        # O_PATH | O_NOFOLLOW opens a link itself instead of failing with ELOOP.
        if flags & os.O_PATH and stat.S_ISLNK(os.fstat(opened).st_mode):
            os.close(opened)
            raise PathChanged(str(path))
        return opened

    def absent_dirs(self, directory: PurePosixPath) -> list[PurePosixPath]:
        """The directories of the link-free pod path ``directory`` its mount does not hold on the
        share, outermost first — the mount's own root among them when the share lacks it: what a
        write into ``directory`` creates. Raises :class:`NotADirectory` for a component present
        as something else, :class:`PathChanged` for one that is now a link."""
        mount = self._mount_of(directory)
        chain = [mount.pod]
        for part in directory.relative_to(mount.pod).parts:
            chain.append(chain[-1] / part)
        for index, pod in enumerate(chain):
            try:
                st = os.lstat(self.host_path(pod))
            except FileNotFoundError:
                return chain[index:]
            if stat.S_ISLNK(st.st_mode):
                raise PathChanged(str(directory))
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectory(str(pod))
        return []

    def make_dirs(self, directory: PurePosixPath, *, mode: int, owner: int) -> int:
        """Open the link-free pod directory ``directory`` beneath its mount's root, creating each
        component the share lacks — with ``mode``, owned ``owner:owner`` — and return its
        descriptor. Walks as :meth:`open` does, never following a link: a link or non-directory met
        on the way, or a component removed under the walk, is :class:`PathChanged`. The mount's
        root is never created (:class:`PathNotFound`)."""
        mount = self._mount_of(directory)
        try:
            fd = os.open(mount.host, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except FileNotFoundError as exc:
            raise PathNotFound(str(directory)) from exc
        try:
            for part in directory.relative_to(mount.pod).parts:
                created = False
                try:
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, mode, dir_fd=fd)
                        created = True
                    except FileExistsError:
                        pass
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nxt
                if created:
                    os.fchown(fd, owner, owner)
                    os.fchmod(fd, mode)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                raise PathChanged(str(directory)) from exc
            raise
        return fd

    def entries(self, directory: PurePosixPath) -> dict[str, Kind]:
        """The entries the pod sees in the link-free directory ``directory``, each as its own kind
        (a link is :attr:`Kind.LINK`, see :meth:`link_kind`). A mount point beneath it shows as a
        directory, over whatever ``work/`` holds by that name; a directory that exists only to be
        mounted over lists those mount points alone."""
        found: dict[str, Kind] = {}
        try:
            fd = self.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except PathNotFound:
            if directory not in self._points and not self.holds_mount(directory):
                raise
        else:
            try:
                with os.scandir(fd) as listing:
                    for entry in listing:
                        if not _is_utf8(entry.name):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            found[entry.name] = Kind.DIRECTORY
                        elif entry.is_symlink():
                            found[entry.name] = Kind.LINK
                        else:
                            found[entry.name] = Kind.FILE
            finally:
                os.close(fd)
        for point in self._points:
            if point != directory and point.is_relative_to(directory):
                found[point.relative_to(directory).parts[0]] = Kind.DIRECTORY
        return found

    def link_kind(self, path: PurePosixPath) -> Kind:
        """What the link at ``path`` leads to in the pod's view: :attr:`Kind.DIRECTORY`, or
        :attr:`Kind.FILE` for anything else — a link that dangles, loops or leaves ``/work`` is
        still an entry the pod lists, and the operations refuse it when it is used."""
        try:
            resolved = self.resolve(str(path))
        except (OutsideWork, PathNotFound, LinkLoop, PathChanged):
            return Kind.FILE
        return Kind.DIRECTORY if resolved.kind is Kind.DIRECTORY else Kind.FILE

    def _mount_of(self, path: PurePosixPath) -> Mount:
        for mount in self._mounts:
            if path.is_relative_to(mount.pod):
                return mount
        raise OutsideWork(f"{str(path)!r} is outside {WORK_MOUNT_PATH}")


def pod_view(
    config: ControllerConfig, storage: StorageManager, env_id: str, meta: EnvMetadata
) -> PodView:
    """The env's ``/work`` view: its ``work/`` folder plus the shared repos its manifest declares.
    Raises :class:`SharedReposUnknown` when the manifest is present but invalid outside recovery
    mode — unparseable, or declaring a shared repo the pod could never mount."""
    mounts = [Mount(WORK_ROOT, storage.work_dir(env_id))]
    if meta.mode is EnvMode.recovery:
        return PodView(mounts)
    path = manifest_path(repo_checkout_dir(storage.work_dir(env_id), meta.repo))
    try:
        manifest = read_manifest(path)
        validate_shared_repos(manifest, config)
    except ManifestNotFound:
        return PodView(mounts)
    except ManifestInvalid as exc:
        raise SharedReposUnknown(str(exc)) from exc
    return PodView(mounts + shared_repo_mounts(storage, env_id, manifest, config.github.clone_host))


def shared_repo_mounts(
    storage: StorageManager, env_id: str, manifest: Manifest, clone_host: str
) -> list[Mount]:
    """Each shared repo ``manifest`` declares, at its pod path over the env's clone of it. Assumes
    the set already validated by :func:`podcomposer.validate_shared_repos`."""
    return [
        Mount(PurePosixPath(shared_repo_mount_path(path)), storage.shared_repo_dir(env_id, slug))
        for path, slug, _url, _ref in normalized_shared_repos(manifest, clone_host)
    ]
