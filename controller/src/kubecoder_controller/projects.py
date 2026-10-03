"""ProjectService — an environment's project list and its project-command proxy (slices 076, 238;
controller-api.md).

``GET /environments/{id}/projects`` is answered here, from files on the ZFS share, in every env
status and with no call to the worker: each listed repo's ``.kubecoder/project.yaml`` is parsed with
the contracts' ``ProjectManifest``, and the rows are the ones the worker's own reader would
produce for the same files. Which repos are listed depends on the status. A running env lists the
repos its pod was composed with: the env ConfigMap's ``repoDirs``, with each shared repo's clone
located through the ``sharedrepo-<slug>`` mounts on the live pod. Any other env lists
``Environment.repos``: ``config.yaml`` as it stands now, or the primary alone for a recovery env or
one with no readable file.

``POST /environments/{id}/projects/{verb}`` forwards to the worker's surface-③ route on the pod IP +
control port, like the code-tunnel / session proxies: the env must be ``running`` (else ``409``),
the pod IP + control token are re-resolved per call, and the worker being unreachable is ``502
worker-unreachable``. The control token is read back from the per-env Secret (the controller
generated it at bring-up but keeps no copy — no DB, D019). A worker ``404`` (unknown ``{verb}`` or a
selector naming no component) → ``404 not-found``; a worker ``500`` (malformed
``.kubecoder/project.yaml``) → ``500 internal``. A command that RUNS but FAILS is a normal ``200``
result (``ok=false``, nonzero ``exitCode``) — the worker already carries it as a 200, so this proxy
passes it straight through and never turns a failing build into an HTTP error.

Both touch disk + k8s before anything else, so that part runs off the event loop via
``anyio.to_thread``; the worker call itself is async ``httpx``.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import anyio.to_thread
import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kubecoder_contracts import (
    Environment,
    EnvStatus,
    ProblemType,
    ProjectCommandResult,
    ProjectListResponse,
    ProjectManifest,
    ProjectView,
)

from . import naming
from .auth import read_control_token
from .errors import (
    ENV_NOT_READY_DETAIL,
    ENV_NOT_READY_TITLE,
    ENV_REQUEST_FAILED_DETAIL,
    ENV_UNREACHABLE_DETAIL,
    ENV_UNREACHABLE_TITLE,
    ProblemException,
)
from .gitclient import repo_slug
from .k8s import K8sClient
from .live import LiveCache, LivePod
from .storage import StorageManager
from .store import EnvironmentStore
from .worker_client import WorkerClient, WorkerUnreachable

logger = logging.getLogger(__name__)

T = TypeVar("T")

_PROJECT_MANIFEST_RELPATH = Path(".kubecoder/project.yaml")
# The in-pod work root the worker resolves repo dirs under, and the prefix its ``/work``-relative
# render strips (``workpath.Display``: ``/work`` itself and ``/workshop`` render verbatim).
_WORK_ROOT = "/work"
_WORK_PREFIX = "/work/"
# The component key that names the repo itself rather than a folder of it.
_ROOT_COMPONENT = "root"


_MERGE_TAG = "tag:yaml.org,2002:merge"


class _ProjectYamlLoader(yaml.SafeLoader):
    """YAML read the way the worker's Go reader (yaml.v3) reads ``project.yaml``: a scalar is its
    literal text (``on``, ``2024`` and ``!!float 1.50`` are strings) unless it is a null, and a
    mapping key given twice is an error."""

    yaml_implicit_resolvers = {}

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: dict[str, int] = {}
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == _MERGE_TAG:
                continue
            if key.value in seen:
                raise yaml.constructor.ConstructorError(
                    None,
                    None,
                    f"mapping key {key.value!r} already defined at line {seen[key.value]}",
                    key.start_mark,
                )
            seen[key.value] = key.start_mark.line + 1
        return super().construct_mapping(node, deep)


_ProjectYamlLoader.add_implicit_resolver(
    "tag:yaml.org,2002:null", re.compile(r"^(?:~|null|Null|NULL|)$"), ["~", "n", "N", ""]
)
_ProjectYamlLoader.add_implicit_resolver(_MERGE_TAG, re.compile(r"^<<$"), ["<"])
for _tag in ("bool", "int", "float", "timestamp"):
    _ProjectYamlLoader.add_constructor(
        f"tag:yaml.org,2002:{_tag}", yaml.SafeLoader.construct_scalar
    )


def _load_project_yaml(data: bytes) -> ProjectManifest:
    """The file's first YAML document — the only one yaml.v3 reads — as a ``ProjectManifest``."""
    loader = _ProjectYamlLoader(data)
    try:
        raw = loader.get_data() if loader.check_data() else None
    finally:
        loader.dispose()
    return ProjectManifest() if raw is None else ProjectManifest.model_validate(raw)


class _ComposedRepoDirs(BaseModel):
    """The one ``env.json`` key the listing reads off the env ConfigMap. Every other key is
    ignored, so a ConfigMap written by an older controller still reads."""

    model_config = ConfigDict(extra="ignore")

    repo_dirs: list[str] = Field(alias="repoDirs")


@dataclass(frozen=True)
class _ListedRepo:
    rel: str  # the repo's /work-relative dir, verbatim — a row's ``repo``
    checkout: Path | None  # where the controller reads the checkout; None when it has none


class ProjectService:
    def __init__(
        self,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        worker_client: WorkerClient,
        storage: StorageManager,
        clone_host: str,
    ) -> None:
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._worker = worker_client
        self._storage = storage
        self._clone_host = clone_host

    async def list(self, env_id: str) -> ProjectListResponse:
        return await anyio.to_thread.run_sync(self._list, env_id)

    async def run(self, env_id: str, verb: str, project: str | None) -> ProjectCommandResult:
        return await self._proxy(
            env_id,
            lambda pod_ip, token: self._worker.run_project_command(pod_ip, token, verb, project),
        )

    # --- the listing -------------------------------------------------------------------

    def _list(self, env_id: str) -> ProjectListResponse:
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        pod = self._cache.get_pod(env_id) if env.status == EnvStatus.running else None
        repos = self._composed_repos(env_id, pod) if pod is not None else self._declared_repos(env)
        rows: list[ProjectView] = []
        for repo in repos:
            manifest = self._read_manifest(env_id, repo)
            if manifest is None:
                continue
            root = posixpath.normpath(posixpath.join(_WORK_ROOT, repo.rel))
            for name, component in manifest.projects.items():
                rows.append(
                    ProjectView(
                        project=name,
                        description=component.description or None,
                        cwd=_display(_resolve_cwd(root, name, component.cwd)),
                        repo=repo.rel,
                    )
                )
        return ProjectListResponse(projects=rows)

    def _composed_repos(self, env_id: str, pod: LivePod) -> list[_ListedRepo]:
        """The repos a running env's pod was composed with, in composed order: the env
        ConfigMap's ``repoDirs``. A dir the pod overmounts with a shared clone is read from that
        clone, every other one from the env's own ``work`` dir."""
        config_map = self._k8s.get_config_map(naming.env_config_map_name(env_id))
        if config_map is None:
            logger.warning("project list env=%s: running with no env ConfigMap", env_id)
            raise ProblemException(
                500, ProblemType.internal, "the environment's composed configuration is missing"
            )
        data = config_map.get("data") if isinstance(config_map, dict) else config_map.data
        repo_dirs = _ComposedRepoDirs.model_validate_json(data["env.json"]).repo_dirs
        shared = dict(pod.shared_repo_mounts)
        work = self._storage.work_dir(env_id)
        return [
            _ListedRepo(
                rel,
                self._storage.shared_repo_dir(env_id, slug)
                if (slug := shared.get(f"{_WORK_PREFIX}{rel}"))
                else work / rel,
            )
            for rel in repo_dirs
        ]

    def _declared_repos(self, env: Environment) -> list[_ListedRepo]:
        """The repos the env's next start composes (``Environment.repos``). A shared repo is read
        from the project's clone of it; one whose url names no clone has no checkout."""
        work = self._storage.work_dir(env.env_id)
        listed: list[_ListedRepo] = []
        for repo in env.repos:
            rel = repo.dir.removeprefix(_WORK_PREFIX)
            checkout: Path | None = work / rel
            if repo.shared:
                try:
                    slug = repo_slug(repo.url, self._clone_host)
                except ValueError:
                    checkout = None
                else:
                    checkout = self._storage.shared_repo_dir(env.env_id, slug)
            listed.append(_ListedRepo(rel, checkout))
        return listed

    def _read_manifest(self, env_id: str, repo: _ListedRepo) -> ProjectManifest | None:
        """The repo's parsed ``project.yaml``; ``None`` when the checkout or the file is absent.
        An empty file is a componentless manifest, as the worker reads it. A file that does not
        parse fails the whole listing."""
        if repo.checkout is None:
            return None
        path = repo.checkout / _PROJECT_MANIFEST_RELPATH
        if not path.is_file():
            return None
        try:
            return _load_project_yaml(path.read_bytes())
        except (yaml.YAMLError, ValidationError) as exc:
            logger.warning("project list env=%s: malformed %s: %s", env_id, path, exc)
            raise ProblemException(
                500,
                ProblemType.internal,
                "a .kubecoder/project.yaml in the environment is malformed",
                detail=f"{repo.rel}/{_PROJECT_MANIFEST_RELPATH}: {_parse_failure(exc)}",
            ) from exc

    # --- the command proxy -------------------------------------------------------------

    async def _proxy(
        self, env_id: str, call: Callable[[str, str], Coroutine[object, object, T]]
    ) -> T:
        """Resolve the target, run the worker call, and map both transport failures (→ 502) and
        worker-origin HTTP errors (404 → not-found, else 500 → internal)."""
        pod_ip, token = await anyio.to_thread.run_sync(self._resolve, env_id)
        try:
            return await call(pod_ip, token)
        except WorkerUnreachable as exc:
            raise self._unreachable(env_id, exc) from exc
        except httpx.HTTPStatusError as exc:
            raise self._worker_origin(env_id, exc) from exc

    def _resolve(self, env_id: str) -> tuple[str, str]:
        """(pod IP, control token) for a running env, or a mapped ProblemException.

        The two pre-flight guards refuse in the **same** words. Both fire on an env the store
        already calls ``running`` — not-running was refused two checks above — so neither is a
        cause the caller can act on differently, and which one fired is a diagnostic: it goes to
        the log."""
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        if env.status != EnvStatus.running:
            raise ProblemException(409, ProblemType.conflict, "environment is not running")
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            logger.debug("project op refused env=%s: no pod IP yet", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.debug("project op refused env=%s: no control token", env_id)
            raise ProblemException(
                502,
                ProblemType.worker_unreachable,
                ENV_NOT_READY_TITLE,
                detail=ENV_NOT_READY_DETAIL,
            )
        return pod.pod_ip, token

    @staticmethod
    def _unreachable(env_id: str, exc: Exception) -> ProblemException:
        """502 with operator-facing copy only — the raw transport error goes to the log, tagged
        with the env. A transport error stringifies to "All connection attempts failed" and names
        neither the env nor the pod IP, so without ``env=`` the log line cannot be tied to the
        environment that failed."""
        logger.warning("worker project op unreachable env=%s: %s", env_id, exc)
        return ProblemException(
            502,
            ProblemType.worker_unreachable,
            ENV_UNREACHABLE_TITLE,
            detail=ENV_UNREACHABLE_DETAIL,
        )

    @staticmethod
    def _worker_origin(env_id: str, exc: httpx.HTTPStatusError) -> ProblemException:
        """Map a worker-origin HTTP status to the controller's own problem+json — a worker 404 →
        404 not-found (unknown ``{verb}`` or a selector naming no component), everything else
        (incl. a 500 from a malformed ``.kubecoder/project.yaml``) → 500 internal — and log the
        raw httpx error, which the operator-facing ``detail`` deliberately never carries.

        The level follows the outcome, as in the session proxy: the mapped 404 is an ordinary
        result whose curated title says what happened, so it logs at ``debug``; the 500
        fall-through tells the operator only that the environment failed, never why, so it logs at
        ``warning``."""
        status = exc.response.status_code
        if status == 404:
            problem = ProblemException(
                404, ProblemType.not_found, "unknown project verb or component"
            )
        else:
            problem = ProblemException(
                500,
                ProblemType.internal,
                "the project command failed inside the environment",
                detail=ENV_REQUEST_FAILED_DETAIL,
            )
        log = logger.warning if problem.problem.status == 500 else logger.debug
        log("worker project op failed env=%s status=%s: %s", env_id, status, exc)
        return problem


def _resolve_cwd(repo_root: str, name: str, cwd: str | None) -> str:
    """A component's effective working directory, as the worker's ``projectcli.ResolveCwd``
    resolves it: an explicit ``cwd`` wins (absolute verbatim, else joined under the repo root);
    without one it is the component key's folder, ``root`` being the repo root itself. The join
    cleans the path, as Go's ``filepath.Join`` does."""
    if cwd:
        if posixpath.isabs(cwd):
            return cwd
        return posixpath.normpath(posixpath.join(repo_root, cwd))
    if name == _ROOT_COMPONENT:
        return repo_root
    return posixpath.normpath(posixpath.join(repo_root, name))


def _display(cwd: str) -> str:
    """``cwd`` rendered ``/work``-relative, as the worker's ``workpath.Display`` renders it."""
    rest = cwd.removeprefix(_WORK_PREFIX)
    return rest if cwd.startswith(_WORK_PREFIX) and rest else cwd


def _parse_failure(exc: yaml.YAMLError | ValidationError) -> str:
    """What is wrong with the file, in the words an author can find it by."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '(document root)'}: {error['msg']}"
            for error in exc.errors()
        )
    return str(exc)
