"""LaunchCwdService — an environment's launch-folder list, ``GET /environments/{id}/sessions/cwds``
(slice 260, controller-api.md).

Answered here, from the ZFS share, in every env status and with no call to the worker. The rule is
the worker's own (``worker/internal/cwds``), and ``contracts_fixtures/launch_cwds.json`` holds the
two implementations to it: per repo, the folder of every file ``git ls-files`` lists under the
exact basename ``CLAUDE.md``, a repo without a commit contributing nothing; the configured repo dirs
first, in configured order, then every other directory one level under ``/work`` in
:func:`compare_names` order, each root scanned once whatever its spelling; each candidate, and the
configured launch folder beside them, rendered ``/work``-relative (D087). The list is read live on
every call and nothing is kept between calls.

Which repos and which launch folder are read depends on the status, as the project list reads them.
A running env is read as its pod was composed — the env ConfigMap's ``repoDirs`` and ``cwd``, and
the ``sharedrepo-<slug>`` mounts on the live pod — so the rule runs over what its worker sees. Any
other env, and a running one whose composed configuration cannot be read, is read as its next start
composes it: ``config.yaml`` as it stands, its ``cwd`` defaulting to the primary repo's dir, or the
primary alone for a recovery env or an absent or invalid file.

The controller reads as root over checkouts the env's user owns, so the read is held to the pod's
``/work`` (D288). Every path it resolves — the work root's entries, each repo's folder, a ``.git``
entry and the git directory a ``.git`` file names — is resolved in pod-path space through
:class:`PodView`; one that leaves ``/work`` contributes nothing, and the search for a ``.git``
climbs no higher than ``/work``. git is handed the git directory and work tree found that way
(``GIT_DIR`` / ``GIT_WORK_TREE``) and does no discovery of its own, which is also why its refusal
of a repository another user owns never arises: git checks ownership only on a repository it
discovered. The files git opens inside a git directory are git's to resolve. A repo's own config
runs no program (``core.fsmonitor`` is off in command scope), nothing is written into the
checkouts, and every git run is bounded by a timeout — env content can block git, as a FIFO in a
git directory does — so one that overruns costs its repo its candidates.

The read touches disk + k8s and runs git, so it runs off the event loop via ``anyio.to_thread``.
"""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import stat
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path, PurePosixPath

import anyio.to_thread
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kubecoder_contracts import (
    Environment,
    EnvMode,
    EnvStatus,
    ProblemType,
    SessionCwdsResponse,
)

from . import naming
from .config import ControllerConfig
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache, LivePod
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
    repo_dir_name,
)
from .pod_paths import (
    WORK_ROOT,
    Kind,
    LinkLoop,
    Mount,
    OutsideWork,
    PathChanged,
    PathNotFound,
    PodView,
    shared_repo_mounts,
)
from .podcomposer import validate_shared_repos
from .storage import StorageManager
from .store import EnvironmentStore

logger = logging.getLogger(__name__)

# How long one git run may take before its repo is given up on. A healthy run takes milliseconds.
GIT_TIMEOUT_SECONDS = 5.0
# The exact (case-sensitive) basename that makes a tracked file's folder a candidate.
_CLAUDE_MD = "CLAUDE.md"
_WORK_PREFIX = "/work/"
_GITFILE_PREFIX = b"gitdir: "
# git's own bound on a ``.git`` file (``read_gitfile_gently``: four times PATH_MAX).
_MAX_GITFILE_BYTES = 4 * 4096
# On every git run: a repo's own ``core.fsmonitor`` — the one setting found to make ``ls-files`` run
# a program — is overridden in command scope, which wins over the repo's config and its includes.
_FSMONITOR_OFF = ("-c", "core.fsmonitor=false")


class _Composed(BaseModel):
    """The two ``env.json`` keys the list reads off the env ConfigMap; every other is ignored."""

    model_config = ConfigDict(extra="ignore")

    repo_dirs: list[str] = Field(alias="repoDirs")
    cwd: str


@dataclass(frozen=True)
class LaunchInputs:
    """What the rule runs over: the env's configured repo dirs and launch folder, as ``env.json``
    carries them, and its ``/work`` as the pod sees it."""

    repo_dirs: Sequence[str]
    cwd: str
    view: PodView


class _NoRepo(Exception):
    """The folder's repository is out of reach or unreadable: it contributes nothing."""


class LaunchCwdService:
    def __init__(
        self,
        config: ControllerConfig,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        storage: StorageManager,
        *,
        git_timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._storage = storage
        self._git_timeout = git_timeout

    async def list(self, env_id: str) -> SessionCwdsResponse:
        return await anyio.to_thread.run_sync(self._list, env_id)

    def _list(self, env_id: str) -> SessionCwdsResponse:
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        pod = self._cache.get_pod(env_id) if env.status == EnvStatus.running else None
        inputs = self._composed(env_id, pod) if pod is not None else None
        return launch_cwds(inputs or self._declared(env), git_timeout=self._git_timeout)

    def _composed(self, env_id: str, pod: LivePod) -> LaunchInputs | None:
        """A running env's inputs as its pod was composed; ``None`` when the env ConfigMap is
        missing or its ``env.json`` does not read."""
        config_map = self._k8s.get_config_map(naming.env_config_map_name(env_id))
        data = None
        if config_map is not None:
            data = config_map.get("data") if isinstance(config_map, dict) else config_map.data
        try:
            composed = _Composed.model_validate_json((data or {})["env.json"])
        except (KeyError, ValidationError) as exc:
            logger.warning(
                "launch folders env=%s: running with no readable env ConfigMap (%s); reading it "
                "as its next start composes it",
                env_id,
                exc,
            )
            return None
        mounts = [Mount(WORK_ROOT, self._storage.work_dir(env_id))] + [
            Mount(PurePosixPath(path), self._storage.shared_repo_dir(env_id, slug))
            for path, slug in pod.shared_repo_mounts
        ]
        return LaunchInputs(composed.repo_dirs, composed.cwd, PodView(mounts))

    def _declared(self, env: Environment) -> LaunchInputs:
        """The inputs the env's next start composes."""
        work = self._storage.work_dir(env.env_id)
        primary = repo_dir_name(env.repo)
        floor = LaunchInputs([primary], primary, PodView([Mount(WORK_ROOT, work)]))
        if env.mode is EnvMode.recovery:
            return floor
        try:
            manifest = read_manifest(manifest_path(repo_checkout_dir(work, env.repo)))
            validate_shared_repos(manifest, self._config)
        except (ManifestNotFound, ManifestInvalid):
            return floor
        mounts = [Mount(WORK_ROOT, work)] + shared_repo_mounts(
            self._storage, env.env_id, manifest, self._config.github.clone_host
        )
        return LaunchInputs(
            [primary] + [extra.path for extra in manifest.repos],
            manifest.cwd or primary,
            PodView(mounts),
        )


def launch_cwds(
    inputs: LaunchInputs, *, git_timeout: float = GIT_TIMEOUT_SECONDS
) -> SessionCwdsResponse:
    """The rule over ``inputs``: the candidates of each root, configured ones first, beside the
    configured launch folder."""
    cwds: list[str] = []
    seen: set[str] = set()
    configured = [_join_work(rel) for rel in inputs.repo_dirs]
    for root in configured + [_join_work(name) for name in _discovered(inputs.view)]:
        if root in seen:
            continue
        seen.add(root)
        cwds.extend(_scan(inputs.view, root, git_timeout))
    return SessionCwdsResponse(cwds=cwds, configured_cwd=_display(_join_work(inputs.cwd)))


def _join_work(rel: str) -> str:
    """``rel`` resolved onto ``/work`` as the worker's ``config.ResolveLaunchCwd`` does: an absolute
    path verbatim, a relative one joined and cleaned."""
    if posixpath.isabs(rel):
        return rel
    return posixpath.normpath(posixpath.join(str(WORK_ROOT), rel))


def _display(path: str) -> str:
    """``path`` rendered ``/work``-relative, as the worker's ``workpath.Display`` renders it."""
    rest = path.removeprefix(_WORK_PREFIX)
    return rest if path.startswith(_WORK_PREFIX) and rest else path


def _discovered(view: PodView) -> list[str]:
    """The names of the directories one level under ``/work``, in :func:`compare_names` order. A
    link is not a directory here, as ``os.ReadDir`` reports it; an unreadable work root has none."""
    try:
        entries = view.entries(WORK_ROOT)
    except (PathNotFound, PathChanged, OSError):
        return []
    names = [name for name, kind in entries.items() if kind is Kind.DIRECTORY]
    return sorted(names, key=cmp_to_key(compare_names))


def _scan(view: PodView, root: str, git_timeout: float) -> list[str]:
    """One root's rendered candidates; nothing for a root that is out of reach, no repo, has no
    commit, or whose git run fails or overruns."""
    try:
        folder, git_dir, work_tree = _locate(view, root)
    except _NoRepo:
        return []

    def git(*args: str) -> str | None:
        return _run_git(folder, git_dir, work_tree, args, git_timeout)

    if git("rev-parse", "HEAD") is None:
        return []
    listing = git("ls-files")
    if listing is None:
        return []
    return _render(root, listing.split("\n"))


def _locate(view: PodView, root: str) -> tuple[Path, Path, Path]:
    """On the share: the folder ``root`` names, the git directory of the repo holding it and that
    repo's work tree — found the way git's own discovery finds them, but in pod-path space and never
    above ``/work``. Raises :class:`_NoRepo` where the pod's git would find no repo or one out of
    the controller's reach."""
    try:
        resolved = view.resolve(root)
    except (OutsideWork, PathNotFound, LinkLoop, PathChanged) as exc:
        raise _NoRepo(root) from exc
    if resolved.kind is not Kind.DIRECTORY:
        raise _NoRepo(root)
    top = resolved.path
    while True:
        git_dir = _git_dir_at(view, top)
        if git_dir is not None:
            return view.host_path(resolved.path), view.host_path(git_dir), view.host_path(top)
        if top == WORK_ROOT:
            raise _NoRepo(root)
        top = top.parent


def _git_dir_at(view: PodView, top: PurePosixPath) -> PurePosixPath | None:
    """The git directory ``top/.git`` gives — itself when a directory, the one it names when a
    ``gitdir:`` file — or ``None`` where git would look on in the parent: no ``.git``, a dangling or
    looping link, or one that is neither a directory nor a regular file."""
    try:
        dot_git = view.resolve(str(top / ".git"))
    except (PathNotFound, LinkLoop):
        return None
    except (OutsideWork, PathChanged) as exc:
        raise _NoRepo(str(top)) from exc
    if dot_git.kind is Kind.DIRECTORY:
        return dot_git.path
    if dot_git.kind is not Kind.FILE:
        return None
    target = _read_gitfile(view, dot_git.path)
    if target is None:
        return None
    try:
        named = view.resolve(target if target.startswith("/") else str(top / target))
    except (OutsideWork, PathNotFound, LinkLoop, PathChanged) as exc:
        raise _NoRepo(target) from exc
    if named.kind is not Kind.DIRECTORY:
        raise _NoRepo(target)
    return named.path


def _read_gitfile(view: PodView, path: PurePosixPath) -> str | None:
    """The path a ``.git`` file names, read as git reads it; ``None`` when the file is not regular.
    Opened non-blocking, so a FIFO never holds the read. Raises :class:`_NoRepo` for a file git
    would refuse: too large, or not a ``gitdir:`` line."""
    try:
        fd = view.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except (PathNotFound, PathChanged) as exc:
        raise _NoRepo(str(path)) from exc
    except OSError as exc:
        if exc.errno != errno.ENXIO:  # a socket, which no open reads
            raise
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > _MAX_GITFILE_BYTES:
            raise _NoRepo(str(path))
        data = os.read(fd, _MAX_GITFILE_BYTES + 1)
    finally:
        os.close(fd)
    if not data.startswith(_GITFILE_PREFIX):
        raise _NoRepo(str(path))
    named = data[len(_GITFILE_PREFIX) :].rstrip(b"\r\n")
    if not named:
        raise _NoRepo(str(path))
    return os.fsdecode(named)


def _run_git(
    folder: Path, git_dir: Path, work_tree: Path, args: Sequence[str], timeout: float
) -> str | None:
    """git's stdout for ``args`` run in ``folder`` against the given repo; ``None`` when it fails
    or overruns ``timeout``, in which case it is killed."""
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(work_tree)}
    cmd = ["git", "-C", str(folder), *_FSMONITOR_OFF, *args]
    try:
        result = subprocess.run(
            cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        logger.warning("launch folders: `git %s` in %s ran past %ss", args[0], folder, timeout)
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace")


def _render(root: str, files: Iterable[str]) -> list[str]:
    """The folders of the ``CLAUDE.md`` files among ``files`` (one root's ``git ls-files`` lines,
    relative to it), rendered ``/work``-relative, de-duplicated, in listing order. A path git
    quotes ends in a quote, so it names no ``CLAUDE.md``."""
    rendered: list[str] = []
    seen: set[str] = set()
    for line in files:
        if posixpath.basename(line) != _CLAUDE_MD:
            continue
        folder = posixpath.dirname(line)
        display = _display(posixpath.normpath(posixpath.join(root, folder)) if folder else root)
        if display not in seen:
            seen.add(display)
            rendered.append(display)
    return rendered


def compare_names(a: str, b: str) -> int:
    """The worker's ``compareNames``: case-insensitive, runs of ASCII digits compared as numbers,
    and names equal by that — a case-only difference, or digit runs equal through zero-padding —
    ordered by code point, which is their UTF-8 byte order, so the order is total."""
    i = j = 0
    while i < len(a) and j < len(b):
        if _is_digit(a[i]) and _is_digit(b[j]):
            ai, bj = i, j
            while i < len(a) and _is_digit(a[i]):
                i += 1
            while j < len(b) and _is_digit(b[j]):
                j += 1
            if c := _compare_digit_runs(a[ai:i], b[bj:j]):
                return c
            continue
        x, y = _lower(a[i]), _lower(b[j])
        if x != y:
            return -1 if x < y else 1
        i += 1
        j += 1
    if c := _compare(len(a) - i, len(b) - j):
        return c
    return _compare(a, b)


def _compare_digit_runs(a: str, b: str) -> int:
    """Two runs of ASCII digits compared as numbers: leading zeros carry no value."""
    a, b = a.lstrip("0") or "0", b.lstrip("0") or "0"
    return _compare(len(a), len(b)) or _compare(a, b)


def _lower(char: str) -> str:
    """Go's ``unicode.ToLower``, a simple case mapping: one character for one. ``str.lower`` maps
    U+0130 alone to two, of which the simple mapping is the first."""
    return char.lower()[0]


def _is_digit(char: str) -> bool:
    return "0" <= char <= "9"


def _compare[T: (int, str)](x: T, y: T) -> int:
    return (x > y) - (x < y)
