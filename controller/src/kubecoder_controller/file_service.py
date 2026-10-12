"""The env file surface's reads (slice 245): read, list and find under an environment's ``/work``.

Each call is addressed by env id and the absolute path a process in the env's dev container would
use, and is answered straight off the share through :mod:`pod_paths` — no worker call, so the env's
pod may be running, stopped or absent. The routes stay thin (D043): every disk touch is here, and
the routes run these blocking calls off the event loop.

The shapes follow gitblit's MCP tools: the listing is directories first with directory paths ending
in ``/`` and ``totalCount``/``limitHit`` paging, and the find takes gitblit's glob syntax
(:mod:`path_glob`) with ``skipped`` counting what its walk did not enter.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath

from kubecoder_contracts import FileEntry, FileFindResult, FileListing, ProblemType

from .config import ControllerConfig
from .errors import ProblemException, unknown_env_problem
from .metadata import MetadataStore
from .path_glob import GlobSyntaxError, PathGlob
from .pod_paths import (
    WORK_ROOT,
    Kind,
    LinkLoop,
    OutsideWork,
    PathChanged,
    PathNotFound,
    PodView,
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
            f"{path!r} changed while the controller was reading it",
            detail="a directory or file on the path was replaced while the call ran; try again",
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


def _name_order(name: str) -> tuple[str, str]:
    return name.casefold(), name


class FileService:
    def __init__(
        self,
        config: ControllerConfig,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        storage: StorageManager,
    ) -> None:
        self._config = config
        self._meta = metadata_store
        self._store = store
        self._storage = storage

    def read(self, env_id: str, path: str) -> FileContent:
        """The bytes of the regular file at ``path`` and their SHA-256 (lowercase hex)."""
        view = self._view(env_id)
        with _refusals(path):
            resolved = view.resolve(path)
            if resolved.kind is Kind.MISSING:
                raise PathNotFound(path)
            if resolved.kind is Kind.DIRECTORY:
                raise _not_a_file(path)
            # O_PATH opens no file: a FIFO, a socket or a device node is typed by the fstat below
            # without the open that would block on it or fail.
            handle = view.open(resolved.path, os.O_PATH)
        try:
            st = os.fstat(handle)
            if not stat.S_ISREG(st.st_mode):
                raise ProblemException(
                    409,
                    ProblemType.not_a_file,
                    f"{path!r} is not a regular file",
                    detail="only regular files are readable",
                )
            if st.st_size > MAX_FILE_BYTES:
                raise _too_large(path)
            # Opens the inode the fstat typed, whatever the path names by now.
            fd = os.open(f"/proc/self/fd/{handle}", os.O_RDONLY | os.O_CLOEXEC)
        finally:
            os.close(handle)
        try:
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

    def list_directory(self, env_id: str, path: str, offset: int, limit: int) -> FileListing:
        """One page of the directory at ``path``: directories first, each group in case-insensitive
        name order, every entry its absolute pod path under the directory's resolved path."""
        view = self._view(env_id)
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
        view = self._view(env_id)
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

    def _view(self, env_id: str) -> PodView:
        meta = self._meta.read(env_id)
        if meta is None:
            raise unknown_env_problem(env_id, has_record=self._store.has_record(env_id))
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
