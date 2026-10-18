"""The env file surface (slice 245): read, list, find, write and delete under an environment's
``/work``.

Each call is addressed by env id and the absolute path a process in the env's dev container would
use, and is answered straight off the share through :mod:`pod_paths` — no worker call, so the env's
pod may be running, stopped or absent. The routes stay thin (D043): every disk touch is here, and
the routes run these blocking calls off the event loop.

The shapes follow gitblit's MCP tools: the listing is directories first with directory paths ending
in ``/`` and ``totalCount``/``limitHit`` paging, and the find takes gitblit's glob syntax
(:mod:`path_glob`) with ``skipped`` counting what its walk did not enter.

A write or a delete holds the env's tree on the lifecycle gate (``EnvGate.file_op``): refused while
a bring-up or teardown is outstanding or the env is being deleted, and holding off one scheduled
meanwhile until it is done. It also holds the path it resolves to on the share (:class:`_PathLocks`)
from its checks through its rename or unlink, so the controller's own calls on one file run one at a
time and an expected hash holds against them; against the pod it stays best-effort. A write replaces
the file by a same-directory rename (storage requirement G3); a refusal leaves no temporary file,
and every refusal but a race with the pod lands before it creates a directory. It never creates a
folder bring-up clones into:
``GitClient.clone_if_absent`` takes a folder without ``.git`` for an absent checkout and clones into
it, which fails on a folder that is not empty.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from kubecoder_contracts import FileEntry, FileFindResult, FileListing, ProblemType

from .config import ControllerConfig
from .env_gate import TreeBusy
from .errors import ProblemException, unknown_env_problem
from .gitclient import repo_slug
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
)
from .metadata import EnvMetadata, EnvOp, MetadataStore
from .path_glob import GlobSyntaxError, PathGlob
from .pod_paths import (
    WORK_ROOT,
    Kind,
    LinkLoop,
    NotADirectory,
    OutsideWork,
    PathChanged,
    PathNotFound,
    PodView,
    Resolved,
    SharedReposUnknown,
    pod_view,
)
from .storage import StorageManager
from .store import EnvironmentStore

# The largest file the REST surface reads or writes (the operator's ruling, 16 MiB).
MAX_FILE_BYTES = 16 * 1024 * 1024
# How many directory entries one find examines before it stops and says so — the bound that keeps
# one broad pattern from tying the controller up.
FIND_ENTRY_BOUND = 100_000
_READ_CHUNK = 1024 * 1024
# gitblit's paging: list_files 100 by default and 1000 at most, find_files 50 and 200.
LIST_DEFAULT_LIMIT = 100
LIST_MAX_LIMIT = 1000
FIND_DEFAULT_LIMIT = 50
FIND_MAX_LIMIT = 200
# The modes a write gives what it creates; an overwrite keeps the file's own.
NEW_FILE_MODE = 0o644
NEW_DIR_MODE = 0o755


@dataclass(frozen=True)
class FileContent:
    data: bytes
    sha256: str


def _outside(detail: str) -> ProblemException:
    return ProblemException(
        403,
        ProblemType.path_outside_work,
        "the path is outside the environment's /work",
        detail=f"{detail}; only absolute paths under /work are reachable",
    )


@contextmanager
def _refusals(path: str) -> Iterator[None]:
    """Map the view's refusals for ``path`` onto surface ①'s problems."""
    try:
        yield
    except OutsideWork as exc:
        raise _outside(str(exc)) from exc
    except PathNotFound as exc:
        raise ProblemException(
            404, ProblemType.not_found, f"no such file or directory: {path!r}"
        ) from exc
    except LinkLoop as exc:
        raise ProblemException(
            409,
            ProblemType.conflict,
            f"too many levels of symbolic links: {path!r}",
        ) from exc
    except PathChanged as exc:
        raise ProblemException(
            409,
            ProblemType.conflict,
            f"{path!r} changed while the controller was using it",
            detail="a directory or file on the path was replaced while the call ran; try again",
        ) from exc
    except NotADirectory as exc:
        raise ProblemException(
            409,
            ProblemType.not_a_directory,
            f"{str(exc)!r} is not a directory",
            detail=f"writing {path!r} needs it as a directory",
        ) from exc


def _not_a_file(path: str) -> ProblemException:
    return ProblemException(
        409, ProblemType.not_a_file, f"{path!r} is not a regular file", detail="it is a directory"
    )


def _too_large(path: str) -> ProblemException:
    return ProblemException(
        413,
        ProblemType.file_too_large,
        f"{path!r} is too large",
        detail=f"the file surface reads and writes files of at most {MAX_FILE_BYTES} bytes",
        extensions={"maxBytes": MAX_FILE_BYTES},
    )


def _open_regular(view: PodView, pod_path: PurePosixPath, path: str) -> tuple[int, os.stat_result]:
    """Open the regular file at the link-free ``pod_path`` for reading; return the descriptor and
    its stat. Anything else present there is ``not-a-file``."""
    # O_PATH opens no file: a FIFO, a socket or a device node is typed by the fstat below without
    # the open that would block on it or fail.
    handle = view.open(pod_path, os.O_PATH)
    try:
        st = os.fstat(handle)
        if not stat.S_ISREG(st.st_mode):
            raise ProblemException(
                409,
                ProblemType.not_a_file,
                f"{path!r} is not a regular file",
                detail="only regular files are read or written",
            )
        # Opens the inode the fstat typed, whatever the path names by now.
        return os.open(f"/proc/self/fd/{handle}", os.O_RDONLY | os.O_CLOEXEC), st
    finally:
        os.close(handle)


def _sha256_of(fd: int) -> str:
    digest = hashlib.sha256()
    while chunk := os.read(fd, _READ_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def _name_order(name: str) -> tuple[str, str]:
    return name.casefold(), name


@dataclass
class _PathLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


class _PathLocks:
    """One lock per host path, for the writes and deletes on it; an entry lives only while a call
    holds or waits on it. Keyed by the share's path, so the envs that mount one shared repo share
    its files' locks. One controller replica (D141) makes an in-process lock enough."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[Path, _PathLock] = {}

    @contextmanager
    def held(self, key: Path) -> Iterator[None]:
        with self._guard:
            entry = self._locks.setdefault(key, _PathLock())
            entry.users += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._guard:
                entry.users -= 1
                if not entry.users:
                    del self._locks[key]


class FileService:
    def __init__(
        self,
        config: ControllerConfig,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        storage: StorageManager,
        hold_tree: Callable[[str], AbstractContextManager[None]],
    ) -> None:
        self._config = config
        self._meta = metadata_store
        self._store = store
        self._storage = storage
        # ``EnvironmentService.hold_tree``: the lifecycle gate's file-op hold, raising TreeBusy.
        self._hold_tree = hold_tree
        self._path_locks = _PathLocks()

    def read(self, env_id: str, path: str) -> FileContent:
        """The bytes of the regular file at ``path`` and their SHA-256 (lowercase hex)."""
        view = self._view(env_id, self._meta_of(env_id))
        with _refusals(path):
            resolved = view.resolve(path)
            if resolved.kind is Kind.MISSING:
                raise PathNotFound(path)
            if resolved.kind is Kind.DIRECTORY:
                raise _not_a_file(path)
            fd, st = _open_regular(view, resolved.path, path)
        try:
            if st.st_size > MAX_FILE_BYTES:
                raise _too_large(path)
            chunks: list[bytes] = []
            size = 0
            # Read to EOF rather than to st_size: the file may grow under a running pod, and the cap
            # holds over what is actually read.
            while chunk := os.read(fd, _READ_CHUNK):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise _too_large(path)
                chunks.append(chunk)
        finally:
            os.close(fd)
        data = b"".join(chunks)
        return FileContent(data, hashlib.sha256(data).hexdigest())

    def write(self, env_id: str, path: str, data: bytes, expected_sha256: str | None) -> str:
        """Replace the file at ``path`` with ``data``, or create it with any missing parent
        directories; return the SHA-256 of ``data``. A link is written through to its resolved
        target and stays in place. With ``expected_sha256``, the file must exist and hash to it."""
        if len(data) > MAX_FILE_BYTES:
            raise _too_large(path)
        owner = self._config.storage.home_uid
        with self._tree_held(env_id) as meta:
            view = self._view(env_id, meta)
            with _refusals(path), self._path_held(view, path, follow_final=True) as resolved:
                if resolved.kind is Kind.DIRECTORY:
                    raise _not_a_file(path)
                if resolved.kind is Kind.MISSING:
                    if expected_sha256 is not None:
                        raise ProblemException(
                            409,
                            ProblemType.conflict,
                            f"{path!r} does not exist",
                            detail="an expected hash guards an overwrite; nothing was written",
                        )
                    self._refuse_a_checkout(env_id, meta, view, resolved.path, path)
                    mode = NEW_FILE_MODE
                    parent = view.make_dirs(resolved.path.parent, mode=NEW_DIR_MODE, owner=owner)
                else:
                    mode = self._overwritable(view, resolved.path, path, expected_sha256)
                    parent = view.open(resolved.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self._replace(parent, resolved.path.name, data, mode, owner)
                finally:
                    os.close(parent)
        return hashlib.sha256(data).hexdigest()

    def delete(self, env_id: str, path: str) -> None:
        """Remove the file at ``path``; a link is removed itself, never its target."""
        with self._tree_held(env_id) as meta:
            view = self._view(env_id, meta)
            with _refusals(path), self._path_held(view, path, follow_final=False) as resolved:
                if resolved.kind is Kind.MISSING:
                    raise PathNotFound(path)
                if resolved.kind is Kind.DIRECTORY:
                    raise ProblemException(
                        409,
                        ProblemType.not_a_file,
                        f"{path!r} is a directory",
                        detail="only files are deleted; nothing is removed recursively",
                    )
                parent = view.open(resolved.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.unlink(resolved.path.name, dir_fd=parent)
                except FileNotFoundError as exc:
                    raise PathNotFound(path) from exc
                except IsADirectoryError as exc:
                    raise PathChanged(path) from exc
                finally:
                    os.close(parent)

    def list_directory(self, env_id: str, path: str, offset: int, limit: int) -> FileListing:
        """One page of the directory at ``path``: directories first, each group in case-insensitive
        name order, every entry its absolute pod path under the directory's resolved path."""
        view = self._view(env_id, self._meta_of(env_id))
        with _refusals(path):
            resolved = view.resolve(path)
            if resolved.kind is Kind.MISSING:
                raise PathNotFound(path)
            if resolved.kind is not Kind.DIRECTORY:
                raise ProblemException(
                    409, ProblemType.not_a_directory, f"{path!r} is not a directory"
                )
            entries = view.entries(resolved.path)
        directories: list[str] = []
        files: list[str] = []
        for name, kind in entries.items():
            if kind is Kind.LINK:
                kind = view.link_kind(resolved.path / name)
            (directories if kind is Kind.DIRECTORY else files).append(name)
        listing = [
            FileEntry(path=f"{resolved.path / name}/", is_directory=True)
            for name in sorted(directories, key=_name_order)
        ] + [
            FileEntry(path=str(resolved.path / name), is_directory=False)
            for name in sorted(files, key=_name_order)
        ]
        return FileListing(
            files=listing[offset : offset + limit],
            total_count=len(listing),
            limit_hit=offset + limit < len(listing),
        )

    def find(self, env_id: str, pattern: str, offset: int, limit: int) -> FileFindResult:
        """One page of the files whose absolute pod path matches ``pattern``, in path order.

        The walk starts at ``/work``, enters only the directories a match can lie under, and never
        follows a link to a directory (it counts in ``skipped``, as does a directory it could not
        read). It examines at most :data:`FIND_ENTRY_BOUND` entries; past that it stops,
        ``truncated`` says so and the directories it left unentered count in ``skipped``."""
        try:
            glob = PathGlob(pattern)
        except GlobSyntaxError as exc:
            raise ProblemException(
                422, ProblemType.validation_error, "unsupported glob pattern", detail=str(exc)
            ) from exc
        root_states = glob.advance(glob.start, str(WORK_ROOT))
        if not glob.advance(root_states, "/"):
            raise _outside(f"pattern {pattern!r} can match no path under /work")
        view = self._view(env_id, self._meta_of(env_id))
        matches: list[str] = []
        skipped = 0
        examined = 0
        truncated = False
        pending: list[tuple[PurePosixPath, frozenset[int]]] = [(WORK_ROOT, root_states)]
        while pending and not truncated:
            directory, states = pending.pop()
            inside = glob.advance(states, "/")
            try:
                entries = view.entries(directory)
            except (PathNotFound, PathChanged):
                skipped += 1
                continue
            for name in sorted(entries):
                if examined == FIND_ENTRY_BOUND:
                    truncated = True
                    break
                examined += 1
                child_states = glob.advance(inside, name)
                if not child_states:
                    continue
                child = directory / name
                kind = entries[name]
                if kind is Kind.LINK:
                    kind = view.link_kind(child)
                    if kind is Kind.DIRECTORY:
                        if glob.advance(child_states, "/"):
                            skipped += 1
                        continue
                if kind is Kind.DIRECTORY:
                    if glob.advance(child_states, "/"):
                        pending.append((child, child_states))
                elif glob.accepts(child_states):
                    matches.append(str(child))
        if truncated:
            skipped += len(pending)
        matches.sort()
        return FileFindResult(
            pattern=pattern,
            files=matches[offset : offset + limit],
            total_count=len(matches),
            limit_hit=offset + limit < len(matches),
            skipped=skipped,
            truncated=truncated,
        )

    @contextmanager
    def _tree_held(self, env_id: str) -> Iterator[EnvMetadata]:
        """Hold the env's tree for one write or delete and yield its record, read under the hold.
        An unknown env is refused before it reaches the gate, whose entries live until a teardown
        prunes them."""
        self._meta_of(env_id)
        try:
            with self._hold_tree(env_id):
                meta = self._meta_of(env_id)
                if meta.op is EnvOp.delete:
                    raise ProblemException(
                        409,
                        ProblemType.conflict,
                        "the environment is being deleted",
                        detail="its files are no longer written or deleted",
                    )
                yield meta
        except TreeBusy as exc:
            raise ProblemException(
                409,
                ProblemType.conflict,
                "the controller is building or removing the environment's /work",
                detail=(
                    "a create, start, reset or delete of the environment is pending or under way; "
                    "write or delete once the environment has settled"
                ),
            ) from exc

    @contextmanager
    def _path_held(self, view: PodView, path: str, *, follow_final: bool) -> Iterator[Resolved]:
        """Hold the host path ``path`` resolves to and yield its resolution, made again under the
        hold: a call the hold kept waiting sees what the one before it left. A resolution that
        lands elsewhere by then is :class:`PathChanged`."""
        key = view.host_path(view.resolve(path, follow_final=follow_final).path)
        with self._path_locks.held(key):
            resolved = view.resolve(path, follow_final=follow_final)
            if view.host_path(resolved.path) != key:
                raise PathChanged(path)
            yield resolved

    def _overwritable(
        self, view: PodView, pod_path: PurePosixPath, path: str, expected_sha256: str | None
    ) -> int:
        """The mode of the regular file at ``pod_path``, once it hashes to ``expected_sha256``."""
        fd, st = _open_regular(view, pod_path, path)
        try:
            if expected_sha256 is not None and _sha256_of(fd) != expected_sha256:
                raise ProblemException(
                    409,
                    ProblemType.conflict,
                    f"{path!r} does not hold the expected content",
                    detail="its SHA-256 differs from the expected hash; nothing was written",
                )
        finally:
            os.close(fd)
        return stat.S_IMODE(st.st_mode)

    def _refuse_a_checkout(
        self, env_id: str, meta: EnvMetadata, view: PodView, target: PurePosixPath, path: str
    ) -> None:
        """Refuse a write that would create ``target``, or a directory above it, where bring-up
        clones a repo the env declares."""
        checkouts = self._checkouts(env_id, meta)
        for created in [*view.absent_dirs(target.parent), target]:
            if view.host_path(created) in checkouts:
                raise ProblemException(
                    409,
                    ProblemType.conflict,
                    f"{str(created)!r} is the checkout of a repo that is not cloned yet",
                    detail=(
                        f"the environment's next bring-up clones a repo it declares into "
                        f"{str(created)!r}, and the clone fails if anything is there; "
                        f"{path!r} is not written"
                    ),
                )

    def _checkouts(self, env_id: str, meta: EnvMetadata) -> frozenset[Path]:
        """The folders bring-up clones into (``EnvironmentService._bring_up``): the primary
        checkout, and the per-env and shared repos the on-disk manifest declares — the primary
        alone when the manifest is absent or invalid."""
        work = self._storage.work_dir(env_id)
        primary = repo_checkout_dir(work, meta.repo)
        try:
            manifest = read_manifest(manifest_path(primary))
        except (ManifestNotFound, ManifestInvalid):
            return frozenset({primary})
        folders = {primary}
        for extra in manifest.repos:
            if extra.shared:
                slug = repo_slug(extra.url, self._config.github.clone_host)
                folders.add(self._storage.shared_repo_dir(env_id, slug))
            else:
                folders.add(work / extra.path)
        return frozenset(folders)

    @staticmethod
    def _replace(parent: int, name: str, data: bytes, mode: int, owner: int) -> None:
        """Put ``data`` at ``name`` in the directory ``parent`` by a same-directory rename of a
        temporary file, so a reader sees the old bytes or the new; a failure removes the
        temporary file."""
        temp = f".kubecoder-write-{secrets.token_hex(8)}"
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            try:
                remaining = memoryview(data)
                while remaining:
                    remaining = remaining[os.write(fd, remaining) :]
                os.fchown(fd, owner, owner)
                os.fchmod(fd, mode)
            finally:
                os.close(fd)
            try:
                os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            except IsADirectoryError as exc:
                raise PathChanged(name) from exc
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)
            raise

    def _meta_of(self, env_id: str) -> EnvMetadata:
        meta = self._meta.read(env_id)
        if meta is None:
            raise unknown_env_problem(env_id, has_record=self._store.has_record(env_id))
        return meta

    def _view(self, env_id: str, meta: EnvMetadata) -> PodView:
        try:
            return pod_view(self._config, self._storage, env_id, meta)
        except SharedReposUnknown as exc:
            raise ProblemException(
                409,
                ProblemType.conflict,
                "the environment's manifest is invalid, so its /work layout is unknown",
                detail=(
                    "its .kubecoder/config.yaml is present but invalid, so which shared repos the "
                    f"environment mounts cannot be told: {exc}"
                ),
            ) from exc
