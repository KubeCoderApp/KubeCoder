from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from kubecoder_contracts import EnvStatus, EventType
from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.environment_service import EnvironmentService
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.events import EventReconciler
from kubecoder_controller.gitclient import GitError
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore, new_metadata
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.store import EnvironmentStore

from .conftest import (
    SAMPLE_CONFIG,
    FakeCoreV1,
    InlineExecutor,
    storage_aligned_config,
)

REPO = "pvginkel/DesignAssistant"


class FakeEmitter:
    def __init__(self) -> None:
        self.events: list[Any] = []

    @property
    def enabled(self) -> bool:
        return True

    def emit(self, envelope: Any) -> None:
        self.events.append(envelope)


def _write_manifest(dest: Any, manifest: Any) -> None:
    path = Path(dest) / ".kubecoder" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    content = manifest if isinstance(manifest, str) else yaml.safe_dump(manifest)
    path.write_text(content, encoding="utf-8")


class WritingGit:
    """Records clones; optionally writes a manifest into the primary checkout / fails.

    ``checkout_manifest`` simulates a default-branch redirection: the first clone writes the
    (terse) ``primary_manifest``, and a subsequent ``checkout`` rewrites the file with the
    full manifest the target branch carries."""

    def __init__(
        self,
        primary_manifest: Any = None,
        *,
        fail: bool = False,
        checkout_manifest: Any = None,
    ) -> None:
        self.clones: list[tuple[str, str, str | None]] = []
        self.checkouts: list[tuple[str, str]] = []
        self._manifest = primary_manifest
        self._checkout_manifest = checkout_manifest
        self._fail = fail
        self._first = True

    def clone_if_absent(self, url: str, dest: Any, ref: str | None = None) -> bool:
        self.clones.append((url, str(dest), ref))
        if self._fail:
            raise GitError("clone exploded")
        if self._first and self._manifest is not None:
            _write_manifest(dest, self._manifest)
        self._first = False
        return True

    def checkout(self, dest: Any, ref: str) -> None:
        self.checkouts.append((str(dest), ref))
        if self._checkout_manifest is not None:
            _write_manifest(dest, self._checkout_manifest)


class Harness:
    def __init__(self, tmp_path: Path, git: Any, core: FakeCoreV1) -> None:
        config = storage_aligned_config(ControllerConfig.model_validate(SAMPLE_CONFIG), tmp_path)
        settings = Settings(
            config_path=tmp_path / "c.yaml",
            namespace="kubecoder-prd",
            node_name="srvk8s4",
            api_token="t",
            github_token="gh",
            catalog_secret_name="kubecoder-secret-catalog",
        )
        self.config = config
        self.core = core
        self.k8s = K8sClient("kubecoder-prd", core)
        self.cache = LiveCache()
        self.meta = MetadataStore(tmp_path)
        self.store = EnvironmentStore(config, settings, self.meta, self.cache)
        self.emitter = FakeEmitter()
        self.reconciler = EventReconciler(self.store, self.meta, self.emitter)
        self.service = EnvironmentService(
            config=config,
            settings=settings,
            k8s=self.k8s,
            metadata_store=self.meta,
            storage=StorageManager(config),
            composer=PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog"),
            git=git,
            capacity=CapacityService(config, settings, self.store, self.k8s),
            store=self.store,
            events=self.reconciler,
            executor=InlineExecutor(),
        )

    def types(self) -> list[EventType]:
        return [e.type for e in self.emitter.events]


def _harness(tmp_path: Path, *, git: Any = None, core: FakeCoreV1 | None = None) -> Harness:
    return Harness(tmp_path, git or WritingGit(), core or FakeCoreV1())


# --- create validation -----------------------------------------------------------------


def test_create_rejects_non_whitelisted_namespace(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.create("stranger/Repo")
    assert exc.value.problem.status == 403
    assert exc.value.problem.type == "namespace-not-whitelisted"


def test_create_rejects_malformed_repo(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.create("not-a-repo")
    assert exc.value.problem.status == 422


def test_create_blocked_when_node_at_cap(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    # SAMPLE_CONFIG caps srvk8s4 at 2 envs; two provisioning envs fill it.
    for i in range(2):
        h.meta.write(new_metadata(f"pvginkel-x{i}-aaaaaa", REPO, EnvOp.create))
    with pytest.raises(ProblemException) as exc:
        h.service.create(REPO)
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "admission-blocked"


# --- create bring-up -------------------------------------------------------------------


def test_create_drops_default_manifest_and_applies_objects(tmp_path: Path) -> None:
    git = WritingGit()  # no manifest in the clone → default is dropped in
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    assert env.status == EnvStatus.provisioning
    env_id = env.env_id
    # metadata + recents
    meta = h.meta.read(env_id)
    assert meta is not None and meta.op == EnvOp.create
    assert h.meta.recents() == [REPO]
    # the primary repo was cloned and a default manifest written to the checkout
    assert git.clones[0][0] == "https://github.com/pvginkel/DesignAssistant.git"
    checkout = h.meta.env_dir(env_id) / "work" / "DesignAssistant"
    assert (checkout / ".kubecoder" / "config.yaml").is_file()
    # config map + control secret + pod applied; no Service (default manifest has no ports)
    assert f"{env_id}-env" in h.core.config_maps
    assert f"{env_id}-control" in h.core.secrets
    assert env_id in h.core.pods_named
    assert env_id not in h.core.services_named  # port-less env → no LoadBalancer Service
    # best-effort provisioning event
    assert EventType.provisioning in h.types()


def test_create_clones_extra_repos_and_makes_service_subfolders(tmp_path: Path) -> None:
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "repos": [{"url": "https://github.com/pvginkel/Specs.git", "path": "Specs", "ref": "main"}],
        "services": ["postgres", {"use": "minio", "expose": [9000]}],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    # extra repo cloned at its path + ref
    assert ("https://github.com/pvginkel/Specs.git", str(env_dir / "work" / "Specs"), "main") in (
        git.clones
    )
    # service subfolders created
    assert (env_dir / "postgres").is_dir()
    assert (env_dir / "minio").is_dir()
    # this manifest exposes minio:9000 → a Service IS created
    assert env.env_id in h.core.services_named


def test_create_follows_ref_redirection_and_rereads_manifest(tmp_path: Path) -> None:
    # The default branch carries only `ref: develop`; the real manifest (with a service) lives
    # on develop. The controller clones the default branch, checks out develop, and re-reads.
    git = WritingGit(
        {"ref": "develop"},
        checkout_manifest={"ref": "develop", "cwd": "DesignAssistant", "services": ["postgres"]},
    )
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)
    primary = str(env_dir / "work" / "DesignAssistant")

    # primary repo cloned off the DEFAULT branch (no ref), then a checkout to develop
    assert git.clones[0] == ("https://github.com/pvginkel/DesignAssistant.git", primary, None)
    assert git.checkouts == [(primary, "develop")]
    # develop's full manifest took effect: a re-read after bring-up shows the redirected ref +
    # the postgres service it declares (and its subfolder on disk)
    assert (env_dir / "postgres").is_dir()
    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.ref == "develop"
    assert "postgres" in [s.name for s in refreshed.services]


def test_create_defaults_cwd_to_repo_dir_when_manifest_omits_it(tmp_path: Path) -> None:
    # A manifest may omit cwd (it is optional); the controller defaults it to the repo's dir.
    git = WritingGit({"capabilities": {"github": "rw"}})  # no cwd, no ref
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    assert git.checkouts == []  # no ref → no branch switch
    env_json = json.loads(h.core.config_maps[f"{env.env_id}-env"]["data"]["env.json"])
    assert env_json["cwd"] == "DesignAssistant"


def test_create_records_error_on_invalid_manifest(tmp_path: Path) -> None:
    git = WritingGit("this: [is not: valid")  # malformed YAML in the clone
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status == EnvStatus.error
    assert refreshed.last_error is not None
    assert refreshed.last_error.type == "validation-error"
    assert EventType.error in h.types()
    # no pod was created
    assert env.env_id not in h.core.pods_named


def test_create_records_error_on_clone_failure(tmp_path: Path) -> None:
    h = _harness(tmp_path, git=WritingGit(fail=True))
    env = h.service.create(REPO)
    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status == EnvStatus.error
    assert refreshed.last_error.type == "internal"


# --- stop / start / delete -------------------------------------------------------------


def _running(h: Harness, env_id: str) -> None:
    """Place a ready pod in the cache so the env reads as running."""
    h.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.1")
    )


def test_stop_deletes_pod_and_marks_stopping(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)  # pod present in cache

    result = h.service.stop(env.env_id)

    assert ("pod", env.env_id) in h.core.deleted
    assert h.meta.read(env.env_id).op == EnvOp.stop
    assert result.status == EnvStatus.stopping  # pod still in cache until the watch fires


def test_stop_is_idempotent_when_already_stopped(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)  # no pod in cache → derives provisioning, but op=create
    h.meta.set_op(env.env_id, EnvOp.stop)  # no pod → stopped

    result = h.service.stop(env.env_id)
    assert result.status == EnvStatus.stopped


def test_stop_unknown_env_is_404(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.stop("nope-000000")
    assert exc.value.problem.status == 404


def test_start_rotates_token_and_recreates_pod(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    first_token = h.core.secrets[f"{env.env_id}-control"].data["controlToken"]
    h.meta.set_op(env.env_id, EnvOp.stop)  # simulate a stopped env

    result = h.service.start(env.env_id)

    assert h.meta.read(env.env_id).op == EnvOp.start
    assert result.status == EnvStatus.starting
    second_token = h.core.secrets[f"{env.env_id}-control"].data["controlToken"]
    assert second_token != first_token  # fresh control token on start (R13)
    assert env.env_id in h.core.pods_named


def test_start_is_idempotent_when_running(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)

    result = h.service.start(env.env_id)
    assert result.status == EnvStatus.running
    assert h.meta.read(env.env_id).op == EnvOp.create  # unchanged — no bring-up


def test_start_blocked_when_node_at_cap(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    h.meta.set_op(env.env_id, EnvOp.stop)
    # fill the node with two other running envs
    for i in range(2):
        other = f"pvginkel-y{i}-bbbbbb"
        h.meta.write(new_metadata(other, REPO, EnvOp.create))
        h.cache.set_pod(other, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    with pytest.raises(ProblemException) as exc:
        h.service.start(env.env_id)
    assert exc.value.problem.status == 409


def test_delete_tears_down_everything_and_emits_deleted(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)
    assert env_dir.is_dir()

    h.service.delete(env.env_id)

    kinds = {kind for kind, _ in h.core.deleted}
    assert kinds == {"pod", "service", "secret", "config_map"}
    assert not env_dir.exists()  # rm -rf'd the env folder
    deleted_events = [e for e in h.emitter.events if e.type == EventType.deleted]
    assert deleted_events and deleted_events[0].data.repo == REPO


def test_delete_emits_deleting_before_deleted(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)  # running first so the delete is a real transition the reconciler emits

    h.service.delete(env.env_id)

    types = h.types()
    assert EventType.deleting in types and EventType.deleted in types
    assert types.index(EventType.deleting) < types.index(EventType.deleted)


def test_delete_unknown_env_is_404(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.delete("missing-000000")
    assert exc.value.problem.status == 404
